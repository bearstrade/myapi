# myapi — container image
# Alpine + python3 (stdlib only, no pip) + git (tag-based upgrades from
# the admin UI) + screen (proxy session) + nginx (built-in reverse
# proxy).
#
# Secrets are NEVER baked in: myapi.env and var/ live in volumes and are
# generated on first start by the entrypoint (token_hex(32), chmod 600).
# .git IS deliberately copied: the admin "Update" button upgrades the
# running container via git tags (services/ops.py: ls-remote/fetch/checkout).
#
# The base image is PINNED to a predictable alpine minor (reproducible
# builds on a clean VDS), MYAPI_IN_DOCKER marks the docker deploy mode
# for services/ops, the SCREENRC path matches the file the entrypoint
# actually writes, nginx snippets carry everything shared by the three
# config variants (plain / ssl / bootstrap), and `nginx -t` runs right
# in the build so a broken config never ships.

FROM alpine:3.24

# explicit identity labels: make the container clearly recognizable
# among other containers on the host
LABEL org.opencontainers.image.title="myapi" \
      org.opencontainers.image.description="Personal mini-proxy to OpenAI-compatible APIs (Alpine + built-in nginx)" \
      org.opencontainers.image.vendor="myapi" \
      org.opencontainers.image.source="https://github.com/bearstrade/myapi"

# ca-certificates: git over https to github.com; tzdata: sane log stamps;
# openssh-client: git@github.com SSH transport for tag upgrades (the repo
# remote is an SSH URL; without ssh the admin "Update" button cannot
# ls-remote)
RUN apk add --no-cache python3 git screen curl bash nginx ca-certificates tzdata openssh-client

WORKDIR /app

# repo WITHOUT var/, tmp/ and secrets (.dockerignore) — but WITH .git
COPY . .

# nginx site config + shared nginx snippets + entrypoint.
# The snippets carry everything shared between the three in-image config
# variants (deploy/docker/nginx.conf plain, deploy/ssl/nginx-ssl.conf.tpl,
# deploy/ssl/nginx-ssl-bootstrap.conf.tpl): proxy profiles, forwarded-proto
# policy, security headers and the full/public location sets — no
# copy-paste across configs. The printf bodies are the single source:
# deploy/ssl/*.tpl and deploy/docker/nginx.conf include these files.
RUN install -d -m 755 /etc/nginx/snippets \
    && printf '%s\n' \
       '# base reverse-proxy profile to in-container myapi (loopback:8800).' \
       '# The forwarded proto goes as $myapi_xfp: every server block sets it' \
       '# to $scheme where this nginx terminates the client scheme itself,' \
       '# and to $http_x_forwarded_proto on the 8082 contour, which by' \
       '# design sits behind an external TLS-terminating reverse proxy' \
       '# (an empty value drops the header when the proxy sent none).' \
       '# NO proxy_read/send_timeout here: nginx forbids the same directive' \
       '# twice in one context, and the SSE variant re-declares longer' \
       '# timeouts — the 300s baseline lives at server level of each config.' \
       'proxy_pass http://127.0.0.1:8800;' \
       'proxy_http_version 1.1;' \
       'proxy_buffering off;' \
       'proxy_cache off;' \
       'proxy_set_header Connection "";' \
       'proxy_set_header Host $http_host;' \
       'proxy_set_header X-Real-IP $remote_addr;' \
       'proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;' \
       'proxy_set_header X-Forwarded-Proto $myapi_xfp;' \
       > /etc/nginx/snippets/myapi-proxy-base.conf \
    && printf '%s\n' \
       '# hardened SSE profile for POST /v1/chat/completions:' \
       '# zero buffering, no compression, request body streams through,' \
       '# chunked transfer, long model generations without a cut-off.' \
       '# X-Accel-Buffering is passed THROUGH: nginx consumes it to keep' \
       '# the response unbuffered but hides the X-Accel-* family from' \
       '# clients by default — proxy_pass_header makes the app signal' \
       '# visible downstream too (proxy clients rely on it).' \
       'include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       'proxy_request_buffering off;' \
       'gzip off;' \
       'tcp_nodelay on;' \
       'tcp_nopush off;' \
       'chunked_transfer_encoding on;' \
       'proxy_set_header Accept-Encoding "";' \
       'proxy_pass_header X-Accel-Buffering;' \
       'proxy_read_timeout 600s;' \
       'proxy_send_timeout 600s;' \
       > /etc/nginx/snippets/myapi-proxy-sse.conf \
    && printf '%s\n' \
       '# security headers (server-level include; no snippet ever defines' \
       '# its own add_header, so this set is inherited by every location)' \
       'add_header X-Content-Type-Options "nosniff" always;' \
       'add_header X-Frame-Options "DENY" always;' \
       'add_header Referrer-Policy "no-referrer" always;' \
       > /etc/nginx/snippets/myapi-security-headers.conf \
    && printf '%s\n' \
       '# full-access location set: admin UI + portal + API +' \
       '# ACME webroot + health. The listener this is included into MUST be' \
       '# loopback-only (SSH tunnel / VPN territory).' \
       'location ^~ /.well-known/acme-challenge/ {' \
       '    root /var/www/certbot;' \
       '    default_type text/plain;' \
       '}' \
       'location = /v1/chat/completions {' \
       '    include /etc/nginx/snippets/myapi-proxy-sse.conf;' \
       '}' \
       'location /v1/ {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location = /portal/login {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '    limit_req zone=myapi_login burst=5 nodelay;' \
       '    limit_req_status 429;' \
       '}' \
       'location / {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location = /health {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '    access_log off;' \
       '}' \
       > /etc/nginx/snippets/myapi-locations-full.conf \
    && printf '%s\n' \
       '# fail-closed public allowlist (the "two contours" model): ONLY the' \
       '# portal, the Bearer proxy contour (/v1/chat/completions,' \
       '# /v1/models), /v1/i18n and /health pass through; everything else' \
       '# (admin UI, admin API, admin js, avatars) answers 404 from nginx.' \
       'location = /v1/chat/completions {' \
       '    include /etc/nginx/snippets/myapi-proxy-sse.conf;' \
       '}' \
       'location = /v1/models {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location = /v1/i18n {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location = /portal {' \
       '    return 301 /portal/;' \
       '}' \
       'location = /portal/login {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '    limit_req zone=myapi_login burst=5 nodelay;' \
       '    limit_req_status 429;' \
       '}' \
       'location ~ ^/portal/(logout|me|keys|usage|usage/export|summary|playground)$ {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location ~ ^/portal/(|index\.html|login\.html)$ {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location ^~ /portal/css/ {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location ^~ /portal/js/ {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location ^~ /css/ {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location ~ ^/js/(ui|i18n|chart)\.js$ {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '}' \
       'location = /health {' \
       '    include /etc/nginx/snippets/myapi-proxy-base.conf;' \
       '    access_log off;' \
       '}' \
       '# fail-closed: everything NOT in the allowlist above -> 404' \
       'location / {' \
       '    return 404;' \
       '}' \
       > /etc/nginx/snippets/myapi-locations-public.conf \
    && install -m 644 deploy/docker/nginx.conf /etc/nginx/http.d/myapi.conf \
    && rm -f /etc/nginx/http.d/default.conf \
    && install -m 755 deploy/docker/entrypoint.sh /usr/local/bin/myapi-entry.sh \
    # validate the in-image nginx config right in the build
    && nginx -t

# forward request logs to container stdout/stderr (docker logs)
RUN ln -sf /dev/stdout /var/log/nginx/access.log \
    && ln -sf /dev/stderr /var/log/nginx/error.log \
    # screen socket dir must exist before the session starts
    && mkdir -p /var/run/screen && chmod 700 /var/run/screen

ENV SCREENDIR=/var/run/screen \
    SCREENRC=/etc/myapi-screenrc \
    MYAPI_IN_DOCKER=1

EXPOSE 80 8081 8082

# curl /health through the in-container nginx, i.e. the full chain;
# /health answers on :80 in ALL three nginx modes (plain, ssl, bootstrap)
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS -m 5 http://127.0.0.1/health || exit 1

CMD ["/usr/local/bin/myapi-entry.sh"]
