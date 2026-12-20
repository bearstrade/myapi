#!/usr/bin/env bash
# myapi — демонтаж: остановить службу, убрать юниты и screen
set -uo pipefail
INST="${1:-myapi}"

echo "Останавливаю и демонтирую инстанс '$INST'…"
systemctl --user stop "$INST.service" "$INST-health.timer" 2>/dev/null || true
systemctl --user disable "$INST.service" "$INST-health.timer" "$INST-health.service" 2>/dev/null || true
screen -S "$INST" -X quit 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/$INST.service" \
      "$HOME/.config/systemd/user/$INST-health.service" \
      "$HOME/.config/systemd/user/$INST-health.timer"
systemctl --user daemon-reload
systemctl --user reset-failed 2>/dev/null || true

echo "Готово. Данные (БД, myapi.env, логи) НЕ тронуты — папка приложения целиком."
echo "Юниты удалены: $INST.service, $INST-health.service, $INST-health.timer"
