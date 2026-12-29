# myapi в Docker — Alpine-образ со встроенным nginx

Один контейнер = nginx (три входа) + myapi (loopback:8800 внутри
контейнера, screen + нянька-цикл). Хостовой nginx (если есть) **не
трогается вообще**. Данные и секреты — в volume-ах и переживают
пересборку. Образ закреплён на `alpine:3.24` (воспроизводимая сборка).

## Модель безопасности «два контура»

| Вход | Публикация (compose) | Что доступно |
|---|---|---|
| **Полный** | `127.0.0.1:${MYAPI_PORT_HOST:-8080} → 80` | админка `/`, портал `/portal/`, весь `/v1/*`, `/health` |
| **Публичный fail-closed** | `127.0.0.1:${MYAPI_PUBLIC_PORT:-8082} → 8082` | СТРОГО белый список: `/v1/chat/completions`, `/v1/models`, `/v1/i18n`, `/portal` (+ статика и API портала, `/css/*`, `/js/ui.js`, `/js/i18n.js`, `/js/chart.js`), `/health`. **Всё остальное — 404 от nginx** (админка `/`, `/index.html`, `/v1/keys*`, `/v1/providers*`, `/v1/users*`, `/v1/settings*`, `/v1/usage*`, `/v1/stats*`, `/v1/ops*`, `/v1/models/available`, `/js/app.js`, `/js/pages/*`, `/avatars/*`) |

Админка пароля НЕ имеет — поэтому полный вход публикуется только на
loopback хоста. С рабочего ноутбука заходят через SSH-туннель:

```sh
ssh -L 8080:127.0.0.1:8080 user@server    # затем открыть http://127.0.0.1:8080/
```

(альтернативы: VPN / WireGuard / Tailscale до хоста).

Публичный вход 8082 слушает loopback и предназначен для **внешнего
reverse-proxy на том же хосте** (Caddy / NPM / хостовой nginx): они
терминируют TLS и проксируют на `http://127.0.0.1:8082`. Готовый
шаблон хостового nginx — [deploy/nginx/myapi-public.conf](../nginx/myapi-public.conf);
пример с поддоменом — ниже. Внутри 8082 nginx отдаёт 404 всему, что не
в белом списке, поэтому даже за внешним прокси админка не светится.
Заголовок `X-Forwarded-Proto` на этом входе не перезаписывается:
передаётся то, что объявил внешний прокси (важно для Secure-cookie
портала за HTTPS).

## Быстрый старт

```sh
docker compose up -d --build     # собрать образ и поднять
curl http://127.0.0.1:8080/health
curl -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8082/   # → 404 (fail-closed)
curl -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8082/health  # → 200
```

Админка: http://127.0.0.1:8080/ (пароля НЕТ — держите вход на
loopback). Юзерский портал: `/portal/` (он же разрешён и на 8082).

## Что внутри образа

- `FROM alpine:3.24` (закреплён минор — не «плавающий» latest),
  `apk add python3 git screen curl bash nginx ca-certificates tzdata
  openssh-client` (myapi — чистый stdlib, без pip). `ENV
  MYAPI_IN_DOCKER=1` — маркер docker-режима для Operations.
- Синтаксис nginx-конфига проверяется **прямо в сборке** (`nginx -t`
  на шаге RUN) — битый конфиг не собирается.
- nginx-сниппеты `/etc/nginx/snippets/myapi-*.conf` собираются при
  сборке образа и переиспользуются всеми тремя вариантами конфига
  (plain / ssl / bootstrap) — без копипасты: прокси-профили,
  security-заголовки и наборы location для полного и публичного входов.
- `.git` **сознательно скопирован в образ** (не в .dockerignore):
  кнопка «Обновить» в админке (Настройки → Операции) поднимает версию
  git-тегами прямо в работающем контейнере; **Секретов в образе нет**:
  `myapi.env`, `var/`, `tmp/` исключены `.dockerignore`-ом.

## Volume-ы (данные переживают пересборку/апгрейд)

| Volume | Куда смонтирован | Что хранит |
|---|---|---|
| `myapi_var` | `/app/var` | SQLite-база (`var/myapi.db`), логи (`var/log/myapi.log`) |
| `myapi_env` | `/app/myapi.env.d` | `myapi.env` (секреты; entrypoint делает symlink `/app/myapi.env` → volume) |

При **первом старте** `myapi.env` генерируется автоматически:
`MYAPI_SECRETS_KEY` и `MYAPI_SESSION_SECRET` по `token_hex(32)`,
права 600, в лог контейнера печатается предупреждение «сгенерированы
НОВЫЕ секреты — сделайте бэкап». Потеря `MYAPI_SECRETS_KEY` делает
секреты провайдеров в БД нечитаемыми — **бэкапьте volume**:

```sh
docker run --rm -v myapi_myapi_env:/data -v "$PWD:/backup" alpine \
    cp /data/myapi.env /backup/myapi.env.backup
```

## Внешний reverse-proxy с поддоменом (Caddy / NPM / хостовой nginx)

Пример с поддоменом — маршрут `api.example.com` → публичный вход
контейнера (fail-closed). Проксировать на **8082**, НЕ на 8080:

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name api.example.com;
    # ... ssl_certificate и security-заголовки — по месту; полный
    # готовый шаблон: deploy/nginx/myapi-public.conf ...
    location / {
        proxy_pass http://127.0.0.1:8082;
        proxy_http_version 1.1;
        proxy_buffering off;                # SSE-стрим обязателен
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 600s;            # долгие генерации моделей
        proxy_send_timeout 600s;
    }
}
```

Подпуть вида `location /myapi/` **не поддерживается сознательно**:
myapi отдаёт абсолютные пути (`/portal/…`, `/v1/…`, `/css/…`) —
используйте поддомен или отдельный домен/порт.

## Оллама хоста

В compose уже прописано `extra_hosts: host.docker.internal:host-gateway`.
Провайдера заводите в админке: base_url
`http://host.docker.internal:11434` (проверено живым прогоном: стрим
и не-стрим насквозь). Замечание: на некоторых хостах фаервол режет
контейнер → хост по не-loopback интерфейсам — проверьте доступность
порта Ollama с контейнера (`docker exec myapi curl -s -o /dev/null
-w '%{http_code}' http://host.docker.internal:11434` → 200).

## SSE-стриминг (сквозной, без буферизации)

Профиль для `POST /v1/chat/completions` (сниппет `myapi-proxy-sse`):
`proxy_buffering off`, `proxy_request_buffering off`, `gzip off`,
`tcp_nodelay on`, `chunked_transfer_encoding on`,
`Accept-Encoding ""` к апстриму, таймауты 600s и
`proxy_pass_header X-Accel-Buffering` (приложение помечает ответ
`X-Accel-Buffering: no`; nginx по умолчанию скрывает семейство
X-Accel-* — сниппет возвращает сигнал клиентам). Живая проверка:

```sh
KEY=...   # Bearer-ключ из админки
curl -N -H "Authorization: Bearer $KEY" \
  http://127.0.0.1:8082/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"<имя>","stream":true,"messages":[{"role":"user","content":"Say hi"}]}'
```

Чанки должны печататься по мере генерации (не пачкой в конце);
в заголовках — `Transfer-Encoding: chunked`,
`Content-Type: text/event-stream`, `X-Accel-Buffering: no`,
без `Content-Encoding: gzip`. Живая проверка таймстампами (чанк №1
доходил до клиента на ~t=0.004s, тогда как апстрим отправлял чанк
№5 на ~t=2.0s) подтверждает: буферизации нет.

## Автоподъём (три пояса)

1. **Нянька внутри entrypoint**: раз в 5 сек проверяет screen-сессию;
   умерла — поднимает заново. Entrypoint также выбирает вариант
   nginx-конфига при каждом старте (plain / ssl / bootstrap — см.
   deploy/ssl/README_RU.md).
2. **HEALTHCHECK** (Dockerfile): `curl /health` через контейнерный
   nginx — насквозь; `docker ps` показывает `healthy/unhealthy`.
   `/health` отвечает на :80 во всех трёх режимах nginx, healthcheck
   не ломается даже в bootstrap-режиме.
3. **`restart: unless-stopped`**: подъём контейнера целиком.

## Логи

- `docker logs -f myapi` — stdout/stderr: entrypoint + nginx;
- volume `myapi_var`: `/app/var/log/myapi.log` — лог прокси (screen).
- Ротация: при старте `deploy/run.sh` файл ≥ `MYAPI_LOG_MAX_BYTES`
  (дефолт 10 МБ) сдвигается в `var/log/myapi.log.1`; настрока через
  env в compose (`environment: MYAPI_LOG_MAX_BYTES=...`).

## Апгрейд

- **Кнопкой «Обновить»** (админка → Настройки → Операции): git-теги,
  применяется в работающем контейнере; нюанс: изменение остаётся в
  слое контейнера — при пересоздании контейнера версия откатится к
  образу.
- **Пересборкой** (канон для VDS): `git pull && docker compose up -d
  --build`. Данные/ключи/SSL-конфиг на месте (volume-ы + `./var/nginx`).
  В SSL-режиме поднимайте слоем ssl — см. deploy/ssl/README_RU.md.

## Управление

```sh
docker compose ps            # статус + health
docker compose logs -f       # логи
docker compose restart       # рестарт контейнера
docker compose down          # стоп (volume-ы остаются)
docker compose down -v       # ВНИМАНИЕ: удалит данные и секреты!
docker exec -it myapi screen -r myapi    # прокси-консоль (выход: Ctrl+A, d)
docker exec -it myapi sh                  # шелл в контейнер
```

Примечание: canonical — `docker compose` **v2**. Старый `docker-compose`
v1 (1.29.x) сломан с Docker Engine 29 (`KeyError: 'ContainerConfig'`
ПОСЛЕ остановки старого контейнера); скрипты deploy/ сами
выбирают v2 и используют v1 только как последний резерв.

## Порты (env)

| Переменная | Дефолт | Смысл |
|---|---|---|
| `MYAPI_PORT_HOST` | 8080 | хост-порт полного входа (→80 в контейнере) |
| `MYAPI_PUBLIC_PORT` | 8082 | хост-порт публичного fail-closed входа (→8082) |
| `MYAPI_ADMIN_PORT` | 8080 | (только ssl-слой) хост-порт админ-входа (→8081) |

В SSL-режиме `MYAPI_ADMIN_PORT` не должен совпадать с
`MYAPI_PORT_HOST`/`MYAPI_PUBLIC_PORT` (ssl-слой публикует админ-вход
на 8080) — `setup-duckdns.sh` проверяет коллизии и сам разводит
порты, если они не заданы (подробнее — deploy/ssl/README_RU.md).
