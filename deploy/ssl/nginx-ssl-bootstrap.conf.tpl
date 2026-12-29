# myapi — SAFE bootstrap config: the window BEFORE the first
# certificate exists. Rendered by
# deploy/ssl/setup-duckdns.sh into ./var/nginx/myapi-bootstrap.conf ON
# THE HOST and written BEFORE the container is ever brought up on
# 0.0.0.0:80 — so the certificate-issuing window exposes NO admin, NO
# portal and NO API over plaintext:
#   :80                 ONLY /.well-known/acme-challenge/ and /health;
#                       everything else answers 503 from nginx;
#   :443                NOT listened (nginx -t would demand the
#                       missing ssl_certificate files);
#   127.0.0.1:8081      full admin access (published only on the host
#                       loopback by the ssl compose layer).
#
# Once the certificate is issued, setup-duckdns.sh renders
# ./var/nginx/myapi-ssl.conf, removes this file and reloads nginx
# (with an nginx -t gate and a fallback back to this bootstrap mode if
# the test fails).
#
# The same snippets as the other variants (installed by the Dockerfile)
# — the full-access location set is shared verbatim.

limit_req_zone $binary_remote_addr zone=myapi_login:1m rate=6r/m;
limit_req_zone $binary_remote_addr zone=myapi_api:10m rate=30r/s;

# admin listener — full access (host-side publish keeps it loopback:
# 127.0.0.1:${MYAPI_ADMIN_PORT:-8080}:8081 in the ssl compose layer; the
# in-container bind must be all-interfaces for DNAT to reach it)
server {
    listen 8081;
    server_name _;

    set $myapi_xfp $scheme;
    client_max_body_size 32m;

    # baseline timeouts (server level; snippets carry no timeouts)
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;

    include /etc/nginx/snippets/myapi-locations-full.conf;
}

# 80: ONLY acme challenges + health — everything else 503
server {
    listen 80;
    server_name {{DOMAIN}} _;
    server_tokens off;

    set $myapi_xfp $scheme;
    client_max_body_size 32m;

    proxy_read_timeout 300s;
    proxy_send_timeout 300s;

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/certbot;
        default_type text/plain;
    }

    # health probe for the docker HEALTHCHECK (kept alive in this mode
    # so the container does not flap while the certificate is issued)
    location = /health {
        include /etc/nginx/snippets/myapi-proxy-base.conf;
        access_log off;
    }

    # no admin, no portal, no API over plaintext — not even for a second
    location / {
        return 503;
    }
}
