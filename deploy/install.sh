#!/usr/bin/env bash
# myapi — установочный скрипт
# Одна команда: bash deploy/install.sh [источник] [имя-инстанса]
# Всё интерактивно, с подтверждениями и справкой в конце.
set -euo pipefail

# ── цвета/локали ────────────────────────────────────────────────
if [[ ${LANG:-} == ru_* ]]; then
  M_WELCOME="Установка myapi — личного мини-прокси к OpenAI-совместимым API"
  M_ASK_SRC="Путь или git-URL источника (пусто = текущая папка)"
  M_ASK_INST="Имя инстанса (экран systemd screen/юнитов; Enter = myapi)"
  M_ASK_PORT="Порт (Enter = 8800)"
  M_ASK_HOST="Привязка host (Enter = 127.0.0.1; снаружи НЕ открывать: админка без пароля)"
  M_ASK_SCREENRC="В ~/.screenrc уже есть файл — дописать myapi-блок в конец? [y/N]"
  M_ASK_ENV="myapi.env уже есть — сохранить секреты и не трогать? [Y/n]"
  M_ASK_ENABLE="Запустить службу сейчас и включить автозапуск? [Y/n]"
  M_DONE="Установка завершена"
  M_HELP_TITLE="ЧТО ДАЛЬШЕ — справка"
else
  M_WELCOME="myapi installer — personal mini-proxy to OpenAI-compatible APIs"
  M_ASK_SRC="Source path or git URL (empty = current directory)"
  M_ASK_INST="Instance name (screen/systemd units; Enter = myapi)"
  M_ASK_PORT="Port (Enter = 8800)"
  M_ASK_HOST="Bind host (Enter = 127.0.0.1; do NOT expose: the admin UI has no password)"
  M_ASK_SCREENRC="~/.screenrc already exists — append the myapi block? [y/N]"
  M_ASK_ENV="myapi.env already exists — keep secrets untouched? [Y/n]"
  M_ASK_ENABLE="Start the service now and enable autostart? [Y/n]"
  M_DONE="Installation complete"
  M_HELP_TITLE="WHAT'S NEXT — quick guide"
fi
ASK() { local d="$1"; shift; local r; read -r -p "$* " r || true; echo "${r:-$d}"; }
YES() { [[ $1 =~ ^[YyДд] ]]; }

echo "== $M_WELCOME =="

# ── 1. источник ─────────────────────────────────────────────────
SRC_DEFAULT="$(pwd)"
if [[ -f "$(pwd)/server.py" && -f "$(pwd)/deploy/run.sh" ]]; then SRC_DEFAULT="(текущая папка) $(pwd)"; fi
SRC="$(ASK "$SRC_DEFAULT" "$M_ASK_SRC:")"
SRC="${SRC#(текущая папка) }"
if [[ $SRC == http* || $SRC == git@* ]]; then
  DST="$(basename "$SRC" .git)"
  DST="$(ASK "$DST" "Куда клонировать? (Enter = ./$DST)")"
  git clone "$SRC" "$DST"
  cd "$DST"
else
  cd "$SRC"
fi
[[ -f server.py && -f deploy/run.sh ]] || { echo "ОШИБКА: server.py/deploy/run.sh не найдены в $(pwd) — это репозиторий myapi?" >&2; exit 1; }
APP_DIR="$(pwd)"
echo "Каталог приложения: $APP_DIR"

# ── 2. зависимости ──────────────────────────────────────────────
MISSING=()
python3 --version >/dev/null 2>&1 || MISSING+=("python3 (>=3.10, только stdlib — зависимостей нет)")
git --version >/dev/null 2>&1 || MISSING+=("git (нужен для апгрейда по тегам)")
screen -v >/dev/null 2>&1 || MISSING+=("screen (запуск в отдельной сессии: sudo apt install screen)")
systemctl --user >/dev/null 2>&1 || MISSING+=("systemd с --user (обычно есть; иначе автоподъём недоступен)")
if ((${#MISSING[@]})); then
  echo "Не хватает:"; printf '  - %s\n' "${MISSING[@]}"
  # Alpine (контейнер/VDS): пакеты ставит сам пользователь — подсказка
  if [[ -f /etc/os-release ]] && grep -q '^ID=alpine$' /etc/os-release; then
    echo "Alpine detected: доустановите недостающее командой"
    echo "  apk add python3 git screen curl bash"
  fi
  YES "$(ASK "n" "Продолжить без них? [y/N]")" || exit 1
fi
echo "OK: python3 $(python3 --version 2>&1 | awk '{print $2}'), screen $(screen -v 2>/dev/null | awk '{print $3}'), systemd $(systemctl --version 2>/dev/null | head -1 | awk '{print $2}')"

# ── 3. параметры инстанса ───────────────────────────────────────
INST="$(ASK "myapi" "$M_ASK_INST:")"
INST=$(echo "$INST" | tr -c 'a-zA-Z0-9_-' '-' | sed 's/^-*//;s/-*$//')
[[ -n $INST ]] || INST=myapi
PORT="$(ASK "8800" "$M_ASK_PORT:")"
HOST="$(ASK "127.0.0.1" "$M_ASK_HOST:")"
ENV_FILE="$APP_DIR/myapi.env"
LOG_DIR="$APP_DIR/var"; mkdir -p "$LOG_DIR"

# ── 4. myapi.env ────────────────────────────────────────────────
gen_hex() { python3 -c "import secrets; print(secrets.token_hex(32))"; }
if [[ -f $ENV_FILE ]]; then
  if YES "$(ASK "y" "$M_ASK_ENV")"; then
    echo "myapi.env сохранён (секреты не тронуты)."
  else
    cp -a "$ENV_FILE" "$ENV_FILE.bak.$(date +%Y%m%d-%H%M%S)"
    printf 'MYAPI_SECRETS_KEY=%s\nMYAPI_SESSION_SECRET=%s\nMYAPI_HOST=%s\nMYAPI_PORT=%s\nMYAPI_ENV=production\n' \
      "$(gen_hex)" "$(gen_hex)" "$HOST" "$PORT" > "$ENV_FILE"
    echo "myapi.env пересоздан (старый — рядом с .bak)"
  fi
else
  printf 'MYAPI_SECRETS_KEY=%s\nMYAPI_SESSION_SECRET=%s\nMYAPI_HOST=%s\nMYAPI_PORT=%s\nMYAPI_ENV=production\n' \
    "$(gen_hex)" "$(gen_hex)" "$HOST" "$PORT" > "$ENV_FILE"
  echo "myapi.env создан."
fi
chmod 600 "$ENV_FILE"

# ── 5. ~/.screenrc ──────────────────────────────────────────────
SCREENRC="$HOME/.screenrc"
if [[ -f $SCREENRC ]] && ! grep -q '^termcapinfo \* ti@:te@$' "$SCREENRC" 2>/dev/null; then
  if YES "$(ASK "n" "$M_ASK_SCREENRC")"; then
    printf '\n# --- myapi ---\ntermcapinfo * ti@:te@\ndefscrollback 10000\nstartup_message off\nhardstatus alwayslastline "%%H | %%n %%t"\nbind r source ~/.screenrc\ndefutf8 on\nautodetach on\nvbell off\n' >> "$SCREENRC"
    echo "~/.screenrc дополнен."
  fi
else
  cat > "$SCREENRC" <<'EOF'
termcapinfo * ti@:te@
defscrollback 10000
startup_message off
hardstatus alwayslastline "%H | %n %t"
bind r source ~/.screenrc
defutf8 on
autodetach on
vbell off
EOF
  echo "~/.screenrc создан."
fi

# ── 6. systemd user-юниты ───────────────────────────────────────
# screen может лежать не в /usr/bin — определяем реальный
# путь, дефолт на случай отсутствия command -v
SCREEN_BIN="$(command -v screen || echo /usr/bin/screen)"
# health-проба: при HOST=0.0.0.0/:: (слушаем все интерфейсы) сам
# healthcheck должен стучаться в loopback, а не в «0.0.0.0» (curl в
# такой host не сходится на части систем)
PROBE_HOST="$HOST"
if [ "$HOST" = "0.0.0.0" ] || [ "$HOST" = "::" ]; then PROBE_HOST="127.0.0.1"; fi
U="$HOME/.config/systemd/user"; mkdir -p "$U"
cat > "$U/$INST.service" <<EOF
# myapi ($INST) — запуск в screen, автоподъём при падении
[Unit]
Description=myapi proxy ($INST) in screen
After=network.target

[Service]
Type=forking
WorkingDirectory=$APP_DIR
ExecStart=$SCREEN_BIN -dmS $INST /bin/bash $APP_DIR/deploy/run.sh
ExecStop=$SCREEN_BIN -S $INST -X quit
RemainAfterExit=no
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
cat > "$U/$INST-health.service" <<EOF
[Unit]
Description=myapi ($INST) health probe

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'curl -fsS -m 5 http://$PROBE_HOST:$PORT/health >/dev/null || systemctl --user restart $INST.service'
EOF
cat > "$U/$INST-health.timer" <<EOF
[Unit]
Description=myapi ($INST) health timer

[Timer]
OnBootSec=60s
OnUnitActiveSec=60s
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload

# linger — автозапуск без открытой сессии (работает и после ребута)
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
  echo "Для автозапуска без залогиненной сессии включаю linger (может спросить пароль sudo):"
  loginctl enable-linger "$USER" || echo "ПРЕДУПРЕЖДЕНИЕ: linger не включён — служба будет останавливаться при выходе из сессии."
fi

# ── 7. запуск ───────────────────────────────────────────────────
if YES "$(ASK "y" "$M_ASK_ENABLE")"; then
  # ошибку enable --now не глотаем молча — показываем
  # диагностику и подсказку (типовая причина: XDG_RUNTIME_DIR в ssh-сессии)
  if ! systemctl --user enable --now "$INST.service" >/dev/null 2>&1; then
    echo "ПРЕДУПРЕЖДЕНИЕ: systemctl --user enable --now $INST.service завершился с ошибкой — диагностика:"
    systemctl --user status "$INST.service" --no-pager 2>&1 | head -15 || true
    echo "Подсказка: часто не установлен XDG_RUNTIME_DIR (ssh-сессия, root-скрипт). Попробуйте:"
    echo "  export XDG_RUNTIME_DIR=/run/user/$(id -u) && systemctl --user daemon-reload && systemctl --user enable --now $INST.service"
  fi
  systemctl --user enable --now "$INST-health.timer" >/dev/null 2>&1 || echo "ПРЕДУПРЕЖДЕНИЕ: health-таймер не запущен (управляй вручную: systemctl --user enable --now $INST-health.timer)"
  sleep 2
  for i in 1 2 3 4 5; do curl -fsS -m 3 "http://$PROBE_HOST:$PORT/health" >/dev/null 2>&1 && break; sleep 1; done
fi

echo
echo "================ $M_DONE ================"
STATUS=$(systemctl --user is-active "$INST.service" 2>/dev/null || echo "—")
HEALTH=$(curl -fsS -m 3 "http://$PROBE_HOST:$PORT/health" 2>/dev/null || echo "нет ответа")
echo "Служба: $STATUS · /health: $HEALTH"
echo
echo "======== $M_HELP_TITLE ========"
cat <<EOF
Админка:        http://$HOST:$PORT/          (пароля НЕТ — держите host=127.0.0.1)
Портал юзеров:  http://$HOST:$PORT/portal/   (юзеров заводит админ: Пользователи → Добавить юзера)
Провайдер:      Админка → Провайдеры → Добавить (Ollama/OpenAI-совместимый; секрет можно хранить в БД под MYAPI_SECRETS_KEY)

Войти в прокси-консоль:   screen -r $INST     (Ctrl+A затем d — выйти, прокси продолжает работать)
Логи (файл):              tail -f $APP_DIR/var/log/myapi.log
Управление службой:       systemctl --user status|start|stop|restart $INST
Автоподъём:               systemd поднимает прокси при падении (Restart=always) и health-таймер раз в минуту проверяет /health
Правка настроек:          $ENV_FILE
                          на лету (без рестарта): MYAPI_SESSION_SECRET, MYAPI_PROVIDER__*; остальное — systemctl --user restart $INST
ВАЖНО — сохраните файл:   $ENV_FILE содержит MYAPI_SECRETS_KEY (шифрование секретов провайдеров в БД).
                          Потеряете ключ — секреты из БД станет невозможно расшифровать.
Апгрейд:                  Админка → Настройки → Операции → «Обновить» (git-теги; активные запросы доиграются, сервер мягко перезапустится)
Удаление:                 bash $APP_DIR/deploy/uninstall.sh $INST
EOF
