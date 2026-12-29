# myapi — SSL на 90 дней: DuckDNS + Let's Encrypt

> Памятка: как за 2 минуты получить бесплатное имя
> (`что-то.duckdns.org`), за одну команду поднять https на контейнерном
> nginx myapi и что делать при смене IP. Скрипт ничего за вас не
> регистрирует: поддомен и токен заводите **вы сами**.

## Что получилось (архитектура)

- Терминация TLS — **контейнерный nginx** myapi (порт 443); хостовой
  nginx не трогается.
- **Fail-closed белый список и в SSL:** на 443 — строгий белый список
  (портал,
  `/v1/chat/completions`, `/v1/models`, `/v1/i18n`, `/health`; всё
  остальное — 404 от nginx). Админка живёт ТОЛЬКО на loopback-входе
  `127.0.0.1:${MYAPI_ADMIN_PORT:-8080} → 8081`: на сервере
  `ssh -L 8080:127.0.0.1:8080 user@server`, затем
  `http://127.0.0.1:8080/`.
- **Персистентный SSL-конфиг:** nginx-конфиг SSL-режима
  рендерится НЕ внутрь эфемерного слоя контейнера, а НА ХОСТ, в
  `./var/nginx/myapi-ssl.conf` (каталог в `.gitignore` через `var/`).
  Слой ssl монтирует его в контейнер read-only
  (`./var/nginx:/etc/nginx/myapi-ssl.d:ro`), entrypoint при КАЖДОМ
  старте подключает найденный файл: **SSL переживает
  `docker compose up -d --build`, пересоздание контейнера и ребут**.
- **Безопасное окно до сертификата:** до выпуска certbot'ом первого
  сертификата контейнер стартует в bootstrap-режиме
  (`./var/nginx/myapi-bootstrap.conf`): на :80 — ТОЛЬКО
  `/.well-known/acme-challenge/` и `/health`, всё остальное — 503;
  443 не слушается; админка — только на loopback-входе. Никакой
  админки по открытому HTTP даже на секунду.
- Сертификат выпускает **certbot** — отдельный сервис `certbot/certbot`
  (оверлей `deploy/ssl/docker-compose.ssl.yml`; в образ myapi certbot
  НЕ вшит). Валидация — **webroot**: nginx отдаёт
  `/.well-known/acme-challenge/` из общего volume `acme_webroot`.
  Entrypoint сервиса — сам certbot: `docker compose run --rm certbot
  certonly|renew …` передаёт аргументы напрямую, без промежуточных
  обёрток-скриптов.
- Ключи и сертификаты живут ТОЛЬКО в volume `letsencrypt` (права 600),
  в образ и git не попадают.
- Имя — поддомен **DuckDNS** (бесплатно): сервис `duckdns` сам держит
  A-запись актуальной (обновление каждые 6 часов, при смене IP вашего
  VDS ничего делать не надо).
- Продление — `certbot renew --webroot` раз в 12 часов (cron на хосте,
  см. «Почему cron на хосте» ниже) + мягкий `nginx -s reload`.
- `renew.sh` не падает загадочно: если `duckdns.env` отсутствует или
  SSL-режим в контейнере не активен — понятное предупреждение и выход
  0 (продлевать нечего).

## Шаг 1 — регистрация DuckDNS (2 минуты, делает владелец)

1. Откройте **https://www.duckdns.org** и войдите через GitHub-login.
2. В поле **add domain** введите метку — например `my-proxy`
   (только маленькие латинские буквы/цифры/дефис внутри, 1–63 символа;
   скрипт отклоняет точки, слэши, пробелы и прочие спецсимволы).
   Получится имя `my-proxy.duckdns.org`.
3. Скопируйте **token** — uuid вверху страницы. Это единственный секрет
   DuckDNS: он и имя утки понадобятся скрипту.
4. Больше ничего не нужно: A-запись скрипт и сервис `duckdns`
   обновляют сами.

## Шаг 2 — одна команда (на VDS)

```bash
bash deploy/ssl/setup-duckdns.sh --production
```

Скрипт интерактивно спросит имя утки и токен, сам:

1. обновит A-запись;
2. сохранит токен в `duckdns.env` (права 600, в `.gitignore` и
   `.dockerignore`);
3. проверит порты: `MYAPI_PORT_HOST=80` или коллизия с
   `MYAPI_ADMIN_PORT` останавливают запуск ПОНЯТНОЙ ошибкой ещё до
   compose (значения читаются из `.env` безопасно, без `source`);
   незаданные базовые loopback-порты сдвигаются на 18080/18082 —
   потому что compose **мержит** порты обоих файлов, и дефолт 8080 у
   базового слоя конфликтовал бы с админ-входом ssl-слоя;
4. запишет `./var/nginx/myapi-bootstrap.conf` (безопасный режим) и
   поднимет ssl-слой — контейнер стартует БЕЗ админки на :80;
5. выпустит сертификат (webroot, валидация через контейнерный nginx);
6. атомарно отрендерит `./var/nginx/myapi-ssl.conf`
   (mktemp + `mv`, никакого фиксированного файла в `/tmp`), удалит
   bootstrap, прогонит `nginx -t` ВНУТРИ контейнера и только потом
   `nginx -s reload`; при провале `nginx -t` вернёт безопасный
   bootstrap-режим (fail-closed);
7. поставит cron продления раз в 12 часов (строка с закреплённым
   `PATH=`);
8. проверит живьём: `https://<утка>/health` → 200,
   `https://<утка>/` → **404** (админка закрыта), 
   `http://127.0.0.1:8080/health` → 200 (админ-loopback) —
   и напечатает СПРАВКУ.

### `--staging` и `--production` (честно)

| Запуск | Сертификат |
|---|---|
| `--staging` | **тестовый** Let's Encrypt (`Fake LE`, браузер покажет предупреждение) — проверка канала без рейт-лимитов |
| `--production` | **боевой** Let's Encrypt |

Переход `--staging` → `--production`: скрипт читает issuer существующего
сертификата; если это Fake LE — добавляет `--force-renewal` (иначе
`--keep-until-expiring` оставил бы untrusted-сертификат до истечения
срока). Повторный запуск `--production` безопасен: существующий боевой
сертификат продлевается по обычным срокам (лимиты LE: 5 дублей/неделю).
Прочие флаги не изменились: `--stand`, `--dry-run`, `--disable-ssl`,
`--help`; запуск без флагов — обзорный прогон, ничего не делает.

## Ручной подъём ssl-слоя (если не через скрипт)

```bash
MYAPI_PORT_HOST=18080 MYAPI_PUBLIC_PORT=18082 MYAPI_ADMIN_PORT=8080 \
  docker compose -f docker-compose.yml -f deploy/ssl/docker-compose.ssl.yml up -d
```

Сдвиг базовых портов обязателен (мерж портов: 8080 занят админ-входом
ssl-слоя). Без переменных — берите `setup-duckdns.sh`, он сделает это сам.

## VDS-шаги (боевая выдача)

1. VDS с **белым IP** (с домашней машины за NAT валидация LE
   невозможна).
2. Открыть в фаерволе порты **80 и 443/TCP**.
3. Установить docker + compose v2, склонировать репозиторий.
4. `bash deploy/ssl/setup-duckdns.sh --production` — ввести утку+токен.
5. Проверка: `curl -fsS https://ваша-утка.duckdns.org/health` → 200;
   `curl -s -o /dev/null -w '%{http_code}' https://ваша-утка.duckdns.org/` → **404**;
   админка — только через SSH-туннель (см. выше).

## Смена IP (переезд VDS, динамический IP)

- **Ничего делать не нужно:** сервис `duckdns` раз в 6 часов делает
  update-запрос. Сертификат при смене IP **не пересоздаётся** (имя то
  же; продление идёт по webroot с нового IP автоматически).
- Форсировать обновление записи: `docker compose -f docker-compose.yml
  -f deploy/ssl/docker-compose.ssl.yml restart duckdns` (с теми же
  переменными портов, что при подъёме).
- Смена **имени утки** = новый сертификат: заново
  `setup-duckdns.sh --production` (старый `duckdns.env` удалить).

## Продление

- Автоматически: cron на хосте (раз в 12 ч) → `deploy/ssl/renew.sh`
  (certbot продлевает, когда осталось <30 дней; после успеха — мягкий
  `nginx -s reload`, соединения не рвутся).
- Логи: `var/log/ssl-renew.log`.
- Вручную принудительно: `bash deploy/ssl/renew.sh --force`;
  dry-run: `--dry-run`.
- Проверить срок: `docker compose -f docker-compose.yml
  -f deploy/ssl/docker-compose.ssl.yml run --rm certbot certificates`.

## Бэкап

- `duckdns.env` — обязательно (`cp duckdns.env /безопасное/место`).
- `./var/nginx/myapi-ssl.conf` — рекомендовано (это просто текст;
  восстановим и рендером из шаблона).
- Volume с ключами: `docker run --rm -v myapi_letsencrypt:/s -v $(pwd):/b alpine tar czf /b/letsencrypt-backup.tgz -C /s .`
  (в архиве приватные ключи — хранить бережно).

## Откат ssl (вернуть http-only)

```bash
bash deploy/ssl/setup-duckdns.sh --disable-ssl
```

Скрипт удаляет `./var/nginx/myapi-ssl.conf` и
`./var/nginx/myapi-bootstrap.conf` НА ХОСТЕ (внутрь read-only
монтирования писать нельзя — так задумано), чистит следы старого
контейнера и перезапускает контейнер: entrypoint возвращается к
plain-http. Сертификат и volume сохраняются. Полная зачистка ssl:
`crontab -e` (удалить строку renew.sh) + `docker compose -f
docker-compose.yml -f deploy/ssl/docker-compose.ssl.yml down` +
`docker volume rm myapi_letsencrypt myapi_acme_webroot`.

## Почему cron на хосте (а не в контейнере)

В контейнере myapi нет systemd и crond (Alpine, entrypoint — «нянька»),
а certbot-образ вообще не имеет демона. Вшивать certbot в образ myapi
запрещено каноном (отдельный обновляемый сервис), монтировать docker
socket внутрь контейнера нельзя (эквивалент root на хосте). Поэтому
12-часовой цикл живёт на хосте обычным crontab; строка cron закрепляет
`PATH` (переменные окружения cron минимальны). Альтернатива без cron:
`screen -dmS ssl-renew deploy/ssl/renew.sh --loop`.

## Локальная проверка конвейера (--stand, без реальных сервисов)

`bash deploy/ssl/setup-duckdns.sh --stand` поднимет отдельный
docker-проект `myapi-stand` (тестовый pebble-CA вместо Let's Encrypt +
копия myapi на 127.0.0.1:8442/8443) и прогонит конвейер на фейковом
имени `myapi-stand.duckdns.org` — рейт-лимиты реального LE не
тратятся, наружу ничего не публикуется. Нюанс: стенд проверяет именно
конвейер выпуска сертификата; персистентность боевого SSL-конфига
живёт на боевом слое (`./var/nginx`).

## Файлы

| Файл | Назначение |
|---|---|
| `deploy/ssl/setup-duckdns.sh` | первая настройка одной командой (`--production`, `--staging`, `--stand`, `--disable-ssl`, `--dry-run`) |
| `deploy/ssl/renew.sh` | цикл продления (cron раз в 12ч; `--force`, `--dry-run`, `--loop`, `--stand-force`) |
| `deploy/ssl/docker-compose.ssl.yml` | ssl-слой: certbot + duckdns + 80/443 + админ-loopback + персистентный `./var/nginx` |
| `deploy/ssl/nginx-ssl.conf.tpl` | шаблон ssl-режима (80: acme+health+301 на домен; 443: fail-closed белый список; 8081: админ) |
| `deploy/ssl/nginx-ssl-bootstrap.conf.tpl` | шаблон безопасного окна ДО сертификата (80: только ACME+/health, / → 503) |
| `./var/nginx/myapi-ssl.conf` | отрендеренный ssl-конфиг (НА ХОСТЕ, персистентный; создаёт скрипт) |
| `./var/nginx/myapi-bootstrap.conf` | bootstrap-конфиг окна выпуска (удаляется после выпуска) |
| `deploy/ssl/stand/` | локальный pebble-стенд (проверка конвейера выпуска без реальных LE/DuckDNS) |
| `duckdns.env` | утка+токен (600, вне git/образа; создаёт скрипт) |
