# nginx → myapi: готовые шаблоны

Два готовых шаблона для nginx НА ХОСТЕ:

| Шаблон | Для какого контура | Куда проксирует |
|---|---|---|
| [myapi.conf](myapi.conf) | ПОЛНЫЙ доступ (админка + портал + API): только loopback/VPN/SSH-туннель — не для публичного входа | `{{MYAPI_HOST}}:{{MYAPI_PORT}}` (обычно `127.0.0.1:8800` — нативный запуск без Docker) |
| [myapi-public.conf](myapi-public.conf) | ПУБЛИЧНЫЙ вход, модель «два контура»: fail-closed белый список | `127.0.0.1:{{MYAPI_PUBLIC_PORT}}` (публичный вход контейнера Docker, compose публикует его как `127.0.0.1:${MYAPI_PUBLIC_PORT:-8082}:8082`) |

### Что разрешено на публичном входе (белый список «два контура»)

`POST /v1/chat/completions` (Bearer, сквозной SSE), `GET /v1/models`
(Bearer), `GET /v1/i18n`, портал (`/portal`, `/portal/`,
`/portal/index.html`, `/portal/login.html`, API
`/portal/login|logout|me|keys|usage|usage/export|summary|playground`,
статика `/portal/css/*`, `/portal/js/*`, `/css/*`, `/js/ui.js`,
`/js/i18n.js`, `/js/chart.js`), `/health`.

**Всё остальное — 404 от nginx**, включая админку `/` и `/index.html`,
все admin-ручки (`/v1/keys*`, `/v1/providers*`, `/v1/users*`,
`/v1/settings*`, `/v1/usage*`, `/v1/stats*`, `/v1/ops*`,
`/v1/models/available`), админ-JS (`/js/app.js`, `/js/pages/*`) и
`/avatars/*`. Админка — только через loopback-вход
`127.0.0.1:8080` (SSH-туннель: `ssh -L 8080:127.0.0.1:8080 user@server`).

Общие для всех локаций вещи вынесены так: в шаблонах security-заголовки
и лимиты объявлены НА УРОВНЕ `server` (nginx наследует их во все
location, потому что ни один location не объявляет свой `add_header`);
в docker-образе общие профили — сниппеты `/etc/nginx/snippets/myapi-*.conf`
(собираются Dockerfile'ом).

## 1. Куда класть

| ОС | путь конфига | примечание |
|---|---|---|
| Alpine | `/etc/nginx/http.d/myapi.conf` | дефолтный `default.conf` удалить/переименовать |
| Debian/Ubuntu (VDS) | `/etc/nginx/conf.d/myapi.conf` | проверить, что `conf.d` включён в `nginx.conf` |

Оба шаблона можно ставить в ОДИН nginx одновременно: имена
`limit_req_zone` у них разные (`myapi_login` в полном, `myapi_public_*`
в публичном) — конфликта зон не будет.

## 2. Подстановка плейсхолдеров

`myapi.conf`: `{{MYAPI_HOST}}`, `{{MYAPI_PORT}}`, `{{SERVER_NAME}}`.
Пример для локального инстанса myapi на порту 8890:

```sh
sed -e 's|{{MYAPI_HOST}}|127.0.0.1|g' \
    -e 's|{{MYAPI_PORT}}|8890|g' \
    -e 's|{{SERVER_NAME}}|_|g' \
    deploy/nginx/myapi.conf | sudo tee /etc/nginx/conf.d/myapi.conf >/dev/null
```

`myapi-public.conf`: `{{SERVER_NAME}}` (домен сайта — по нему
`ssl_certificate /etc/letsencrypt/live/<домен>/…`) и
`{{MYAPI_PUBLIC_PORT}}` (обычно `8082`):

```sh
sed -e 's|{{SERVER_NAME}}|api.example.com|g' \
    -e 's|{{MYAPI_PUBLIC_PORT}}|8082|g' \
    deploy/nginx/myapi-public.conf | sudo tee /etc/nginx/conf.d/myapi-public.conf >/dev/null
```

Сертификат в шаблоне — letsencrypt хоста; при другом способе выпуска
(Caddy/NPM на этом же nginx не нужен, свой путь к сертификатам и т.п.)
поправьте `ssl_certificate`/`ssl_certificate_key` или возьмите из
шаблона только 443-сервер со своим путём.

## 3. Проверка и запуск

```sh
nginx -t                  # синтаксис
# Debian/Ubuntu (systemd):
sudo systemctl reload nginx
# Alpine (без systemd):
nginx                     # старт · nginx -s reload · nginx -s stop
```

## 4. Живые пробы (после старта)

```sh
# публичный вход (fail-closed белый список):
curl -fsS http://127.0.0.1/health                       # → 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1/            # → 404
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1/v1/keys     # → 404
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1/js/app.js   # → 404
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1/portal/     # → 200
KEY="sk-..."   # Bearer-ключ из админки
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $KEY" \
     http://127.0.0.1/v1/models                        # → 200 (без ключа → 401 от myapi)

# сквозной SSE-стрим (чанки печатаются по мере генерации, не пачкой):
curl -N -H "Authorization: Bearer $KEY" http://127.0.0.1/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"<имя-модели>","stream":true,"messages":[{"role":"user","content":"Say hi"}]}'
```

Признаки стрима без буферизации: ответ печатается по мере генерации;
в заголовках `Transfer-Encoding: chunked`,
`Content-Type: text/event-stream`, `X-Accel-Buffering: no`,
отсутствует `Content-Encoding: gzip` (`curl -sI`/`curl -N -D -`).
Шаблон уже содержит полный SSE-профиль: `proxy_buffering off`,
`proxy_request_buffering off`, `gzip off`, `tcp_nodelay on`,
`Accept-Encoding ""` к апстриму и таймауты 600s для chat/completions.

Проверка 301-редиректа (публичный шаблон, http→https):

```sh
curl -s -D - -o /dev/null -H 'Host: evil.example.com' http://127.0.0.1/x | grep -i location
# Location: https://<ваш-домен>/x  — НЕ evil.example.com (open redirect закрыт:
# редирект ведёт на отрендеренный {{SERVER_NAME}}, а не на подменный Host)
```

## 5. Заметки

- `client_max_body_size 32m` — с запасом для больших запросов.
- `limit_req`: на `/portal/login` — 6 запросов/мин с burst 5 (лишние →
  429, поверх серверного login_guard); на публичном входе — мягкая
  зона 30 r/s (burst 40 nodelay) против случайного флуда.
- Таймауты: 300s базово, 600s на `/v1/chat/completions` — долгие
  генерации моделей без обрыва.
- myapi держит `MYAPI_HOST=127.0.0.1`; наружу смотрит ТОЛЬКО nginx.
  Админка без пароля — не открывайте её напрямую на 0.0.0.0.
- SSL в `myapi.conf` НЕ настраивается (полный контур — loopback/VPN).
  Публичный шаблон (`myapi-public.conf`) уже с `listen 443 ssl`.
  Альтернатива хостовому nginx — встроенный SSL-слой Docker-контура:
  deploy/ssl/README_RU.md (DuckDNS + certbot, персистентный конфиг).
