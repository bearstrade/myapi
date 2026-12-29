# myapi — nginx config INSIDE the container when SSL is active
#. Rendered by deploy/ssl/setup-duckdns.sh
# from this template ({{DOMAIN}} replaced with the DuckDNS name) into
# ./var/nginx/myapi-ssl.conf ON THE HOST — the persistent read-only
# bind mount /etc/nginx/myapi-ssl.d inside the container. The
# entrypoint links it into /etc/nginx/http.d/myapi-ssl.conf on EVERY
# container start, so SSL survives `docker compose up -d --build`,
# container recreation and host reboots. Rolling back:
# delete the file on the host + restart, or
# `deploy/ssl/setup-duckdns.sh --disable-ssl`.
#
# Fail-closed contour: :443 serves the strict public
# allowlist (portal + Bearer API + i18n + /health; everything else 404
# from nginx), the admin UI lives ONLY on the 127.0.0.1:8081 listener
# (published 127.0.0.1:${MYAPI_ADMIN_PORT:-8080} by the ssl compose
# layer — SSH tunnel `ssh -L 8080:127.0.0.1:8080 user@server`).
#
# Port 80 keeps: ACME webroot (renewals!), /health (docker HEALTHCHECK)
# and a 301 to the REAL domain — never to a client-supplied Host
# ($host would be an open redirect).
#
# Location sets, proxy/SSE profiles and security headers are shared
# nginx snippets (installed by the Dockerfile) — no copy-paste with the
# plain variant.

limit_req_zone $binary_remote_addr zone=myapi_login:1m rate=6r/m;
limit_req_zone $binary_remote_addr zone=myapi_api:10m rate=30r/s;

# admin listener — full access. Binds ALL interfaces inside the
# container ON PURPOSE (a published port arrives via DNAT to the eth0
# address; an in-container 127.0.0.1 bind would be unreachable); the
# loopback-only guarantee lives on the HOST side: deploy/ssl/
# docker-compose.ssl.yml publishes it as 127.0.0.1:${MYAPI_ADMIN_PORT:-8080}:8081
server {
    listen 8081;
    server_name _;

    set $myapi_xfp $scheme;
    client_max_body_size 32m;

    # baseline timeouts (server level; the SSE snippet raises to 600s
    # for /v1/chat/completions — no re-declaration inside one block)
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;

    include /etc/nginx/snippets/myapi-locations-full.conf;
}

# 80: acme + health + redirect
server {
    listen 80;
    server_name {{DOMAIN}} _;
    server_tokens off;

    set $myapi_xfp $scheme;
    client_max_body_size 32m;

    proxy_read_timeout 300s;
    proxy_send_timeout 300s;

    # ACME webroot — MUST stay on plain HTTP (LE validation)
    location ^~ /.well-known/acme-challenge/ {
        root /var/www/certbot;
        default_type text/plain;
    }

    # health probe: docker HEALTHCHECK hits http://127.0.0.1/health —
    # plain HTTP, no redirect, no access-log noise
    location = /health {
        include /etc/nginx/snippets/myapi-proxy-base.conf;
        access_log off;
    }

    # 301 to the REAL domain: {{DOMAIN}} is a rendered constant, so a
    # forged Host header cannot turn this into an open redirect
    location / {
        return 301 https://{{DOMAIN}}$request_uri;
    }
}

# 443: ssl termination + the same strict fail-closed allowlist as :8082
server {
    listen 443 ssl;
    http2 on;
    server_name {{DOMAIN}} _;

    ssl_certificate     /etc/letsencrypt/live/{{DOMAIN}}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{{DOMAIN}}/privkey.pem;

    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_cache shared:MYAPI_SSL:10m;
    ssl_session_timeout 1d;
    ssl_session_tickets off;

    server_tokens off;
    client_max_body_size 32m;

    proxy_read_timeout 300s;
    proxy_send_timeout 300s;

    # this nginx terminates the client scheme (https) itself
    set $myapi_xfp $scheme;

    # server-level headers (HSTS + the shared security set): inherited
    # by every location because no snippet defines its own add_header
    add_header Strict-Transport-Security "max-age=31536000" always;
    include /etc/nginx/snippets/myapi-security-headers.conf;

    # gentle per-IP flood guard; /portal/login overrides with the
    # stricter myapi_login zone (see the shared public locations)
    limit_req zone=myapi_api burst=40 nodelay;

    include /etc/nginx/snippets/myapi-locations-public.conf;
}
