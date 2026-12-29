<div align="center">

# 🛡️ myapi

**English** · [Русский](README_RU.md)

**One address, one key — all your language models**

A personal AI gateway with an OpenAI-compatible API: your home Ollama,
OpenAI, OpenRouter and a dozen other providers — behind a single
Bearer key, with token budgets, usage statistics and a tidy admin
panel. Pure Python on the standard library: no pip, no npm, no build
step.

`Python 3.10+ (stdlib)` · `SQLite` · `Docker or bare metal` · `Zero npm / Zero pip` · `MIT`

[Installation](#-installation--pick-your-scenario) ·
[First 5 minutes](#-first-5-minutes-provider--key--client) ·
[Troubleshooting](#-common-problems-troubleshooting)

</div>

---

## 🤔 What it is, in 30 seconds

The situation: you have access to language models — a home Ollama, a
paid OpenAI or OpenRouter key — and you want to use them from your
laptop, phone, scripts, and share them with a couple of friends
**without handing out your main key** or worrying about other
people's spending.

**myapi** is a tiny server that becomes your single
OpenAI-compatible entry point:

- 🔑 **Personal keys instead of the main one.** Every device and every
  person gets their own `myapi-…` Bearer key with separate input and
  output budgets (in tokens). A key can be frozen, revoked or
  re-issued at any time; the remaining budget is visible in the
  panel.
- 🔌 **Speaks the OpenAI API.** `POST /v1/chat/completions` with
  end-to-end SSE streaming (token by token) and `GET /v1/models`.
  Open WebUI, Cursor, Cline, Continue, the official OpenAI SDK and
  anything labeled "OpenAI-compatible" just work.
- 📊 **Counts every token.** Charts and tables by day, provider and
  key — you can see who spent what and how much is left.
- 👤 **A self-service portal for friends.** A person logs in at
  `/portal/` and sees only their own keys and their own usage.
  Providers, settings and other people's keys are completely hidden.
- 📦 **Yours, all of it.** A single SQLite file; provider secrets are
  stored encrypted; the server does not collect or store your chats —
  only token counters.

The interface is English by default; Russian can be enabled in the
admin settings — the switch appears in both the admin panel and the
portal.

## 🖼️ Screenshots

Demo data, real interface (dark theme is the product invariant):

| Dashboard | Usage |
|---|---|
| ![Dashboard](assets/admin-dashboard-en.png) | ![Usage](assets/admin-usage-en.png) |

| Providers | Keys |
|---|---|
| ![Providers](assets/admin-providers-en.png) | ![Keys](assets/admin-keys-en.png) |

| User portal — my usage | User portal — my keys |
|---|---|
| ![Portal usage](assets/portal-usage-en.png) | ![Portal keys](assets/portal-keys-en.png) |

The full set — including Users, Settings and the portal login/help
screens — lives in [`assets/`](assets). The same interface is available
in Russian (see [`README_RU.md`](README_RU.md)).

## 🔐 How the security is set up

The core idea is **two contours**. The admin panel has **no
password** (it is a personal tool), so it never faces the internet at
all: the port listens on the server's loopback only (`127.0.0.1`).
Only the public contour faces outward, protected by a strict path
allowlist — anything not on the list gets a `404` from nginx, even if
the request arrived through an external proxy ("fail-closed").

```
                              INTERNET
                                 │
      ┌──────────────────────────▼───────────────────────────────┐
      │        the server (VPS) · nginx inside the myapi box     │
      │                                                          │
      │  PUBLIC CONTOUR · HTTPS :443 · allowlist:                │
      │    POST /v1/chat/completions  ← myapi-… Bearer key       │
      │    GET  /v1/models            ← myapi-… Bearer key       │
      │    GET  /portal/              ← user login + password    │
      │    GET  /health                                          │
      │    everything else → 404 (fail-closed)                   │
      │                                                          │
      │  ADMIN PANEL · loopback only, invisible to the internet: │
      │    127.0.0.1:8080  (providers, keys, budgets, users)     │
      └────────────▲────────────────────────────────────▲────────┘
                   │                                    │
    SSH tunnel     │ ssh -L 8080:127.0.0.1:8080 …       │ HTTPS :443
    (your laptop   │                                    │ (Bearer / portal)
     only)         │                                    │
      ┌────────────┴─────────────┐       ┌─────────────┴─────────────┐
      │  http://127.0.0.1:8080   │       │  OpenAI clients, browser  │
      │  (admin panel, remote)   │       │  (Open WebUI, Cursor, SDK)│
      └──────────────────────────┘       └───────────────────────────┘
```

An **SSH tunnel** gets you into the admin panel from your own laptop
— a "wire" inside an encrypted SSH session that makes the server's
port reachable on your machine. The command

```bash
ssh -L 8080:127.0.0.1:8080 user@SERVER_IP
```

means: "for as long as I am connected, listen on port 8080 on my
laptop and forward everything that arrives there to the server's
`127.0.0.1:8080`". While that terminal window stays open, your
`http://127.0.0.1:8080` is the admin panel on the server. Close the
window and the "wire" disappears; just run the command again.

## 📑 Table of contents

1. [What you need up front](#-what-you-need-up-front)
2. [Installation — pick your scenario](#-installation--pick-your-scenario)
   - [Scenario 1 · VPS on the internet + HTTPS (DuckDNS)](#scenario-1--vps-on-the-internet--https-duckdns)
   - [Scenario 2 · Your own reverse proxy (nginx / Caddy / NPM)](#scenario-2--your-own-reverse-proxy-nginx--caddy--npm)
   - [Scenario 3 · At home, on your own PC + Ollama](#scenario-3--at-home-on-your-own-pc--ollama)
   - [Scenario 4 · Without Docker (Linux + systemd)](#scenario-4--without-docker-linux--systemd)
3. [First 5 minutes: provider → key → client](#-first-5-minutes-provider--key--client)
4. [Maintenance: updates, backups, logs](#-maintenance)
5. [Common problems (Troubleshooting)](#-common-problems-troubleshooting)
6. [Detailed guides by file](#-detailed-guides-by-file)
7. [Limitations](#-limitations)
8. [Mini-FAQ](#-mini-faq)
9. [Contributing and license](#-contributing-and-license)

## 🧰 What you need up front

**Docker + compose v2** — the only requirement for scenarios 1–3.
Check that everything is in place:

```bash
docker --version           # Docker itself
docker compose version     # exactly v2: the command has a SPACE, no dash
```

No Docker? On Ubuntu/Debian one command installs it via the official
script:

```bash
curl -fsSL https://get.docker.com | sh
```

**Scenario A — at home, on your own PC:** Docker is enough (Docker
Desktop on Windows/macOS, Docker Engine with the compose plugin on
Linux). Ollama is optional: a cloud provider works just as well.

**Scenario B — a server on the internet (VPS):**

- A VPS with a public (non-NAT) IP — 1 vCPU and 512 MB–1 GB of RAM
  are plenty (Ubuntu 22.04/24.04 or Debian 12 is a typical choice);
- an SSH client on your laptop (built into Linux and macOS; on
  Windows use PowerShell or Windows Terminal);
- a basic firewall — open only what is needed:

```bash
sudo ufw allow 22,80,443/tcp    # SSH + HTTP (certificate issuance) + HTTPS
sudo ufw enable
```

## 🚀 Installation — pick your scenario

> 🤖 **Install with an AI agent:** copy this link and send it to your
> AI agent — it will ask you a few questions and install everything
> itself:
> <https://raw.githubusercontent.com/bearstrade/myapi/main/AGENT_INSTALL.md>

| Scenario | Best when… |
|---|---|
| [1 · VPS + HTTPS (DuckDNS)](#scenario-1--vps-on-the-internet--https-duckdns) | a server on the internet, your own domain and certificate — from scratch, free |
| [2 · Your own reverse proxy](#scenario-2--your-own-reverse-proxy-nginx--caddy--npm) | nginx / Caddy / NPM already runs on the server |
| [3 · At home, on your own PC](#scenario-3--at-home-on-your-own-pc--ollama) | just trying it out locally, talking to a home Ollama |
| [4 · Without Docker](#scenario-4--without-docker-linux--systemd) | the classic way: Python right on Linux + systemd |

---

### Scenario 1 · VPS on the internet + HTTPS (DuckDNS)

The classic path: you rented your first VPS with a public IP and want
a real address like `my-proxy.duckdns.org` with a real HTTPS
certificate. Free, takes about five minutes.

#### Step 1 — clone and run

On the server:

```bash
git clone https://github.com/bearstrade/myapi.git
cd myapi
docker compose up -d --build
```

The first run builds the image (1–2 minutes) and starts the `myapi`
container. A quick check:

```bash
curl http://127.0.0.1:8080/health
# {"status": "ok", "version": "0.5.0", "db": "ok"}
```

#### Step 2 — reach the admin panel (SSH tunnel)

On **your laptop**, open a terminal:

```bash
ssh -L 8080:127.0.0.1:8080 user@SERVER_IP
```

and keep that window open (⚠️ do not close it while you work — the
tunnel lives as long as the SSH session does). Now open
`http://127.0.0.1:8080` in your laptop's browser — that is the admin
panel on the server. To leave SSH: `exit` or Ctrl+D; to come back,
run the command again.

Why it works this way: the admin panel has no password, so port 8080
listens **only inside the server** and is not reachable from the
internet at all. The tunnel is a safe private "wire" for you. (If you
already have a VPN to the server, the admin panel is reachable via
the VPN address too — the point is the same: the port is never opened
to the public internet.)

#### Step 3 — a free domain and HTTPS (DuckDNS + Let's Encrypt)

1. Go to [duckdns.org](https://www.duckdns.org) (sign in with a
   GitHub account). In the **add domain** field, type a name you
   invent — say `my-proxy` (lowercase latin letters, digits, hyphens).
   You get the address `my-proxy.duckdns.org`.
2. Copy the **token** from the same page (the uuid at the top) — it
   is DuckDNS's only "password", and the script will need it.
3. On the server, inside the myapi folder:

```bash
bash deploy/ssl/setup-duckdns.sh --production
```

The script asks for the subdomain and the token, then does the rest
by itself: updates the DNS record, issues a Let's Encrypt certificate
(90 days), turns on HTTPS in the built-in nginx, installs automatic
renewal (checked every 12 hours) and prints a help screen with ready
made checks.

> 💡 For a first dry run there is `--staging` — Let's Encrypt's test
> CA (your browser will show a warning), but with no rate limits.
> Once you see everything works, repeat with `--production`: the
> script replaces the test certificate with a real one on its own.

#### Step 4 — verify that it is locked down

```bash
curl -fsS https://my-proxy.duckdns.org/health
# → 200, JSON with "status": "ok"

curl -s -o /dev/null -w '%{http_code}\n' https://my-proxy.duckdns.org/
# → 404  (the admin panel is invisible from the internet — exactly right)

curl -s -o /dev/null -w '%{http_code}\n' https://my-proxy.duckdns.org/portal/
# → 200  (the user portal is up)
```

The admin panel is still reachable only through the SSH tunnel
(step 2).

---

### Scenario 2 · Your own reverse proxy (nginx / Caddy / NPM)

If your server already runs its own nginx, Caddy or Nginx Proxy
Manager — do **not** point them at port 8080 (that is the full
entrance, admin panel included). External proxies get a separate
entrance, **`127.0.0.1:8082`** — fail-closed: only the public contour
passes through (chat endpoints, `/v1/models`, the portal, `/health`),
and the admin panel cannot sneak through even by accident.

A ready-made template for a host nginx (HTTPS, the allowlist,
password-guessing rate limits — already configured):
[deploy/nginx/myapi-public.conf](deploy/nginx/myapi-public.conf).

A minimal example for your own nginx site — note the anti-buffering
directives, otherwise the stream will arrive in one lump:

```nginx
server {
    listen 443 ssl;
    server_name api.example.com;
    # ssl_certificate / ssl_certificate_key — your certificate paths
    client_max_body_size 32m;               # images and long requests

    location / {
        proxy_pass http://127.0.0.1:8082;
        proxy_http_version 1.1;
        proxy_buffering off;                # SSE: no buffering
        gzip off;                           # SSE: no compression
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;       # real IP for 429 protection
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 600s;            # long model generations
    }
}
```

The same minimum for **Caddy**:

```caddyfile
api.example.com {
    reverse_proxy 127.0.0.1:8082 {
        flush_interval -1                   # SSE: push chunks out at once
    }
}
```

One nuance: myapi serves absolute paths (`/v1/…`, `/portal/…`), so
proxy the root of a domain or a subdomain, not a sub-path like
`/myapi/`. myapi itself also marks streaming responses with
`X-Accel-Buffering: no` — an honest proxy honors it automatically.

---

### Scenario 3 · At home, on your own PC + Ollama

```bash
git clone https://github.com/bearstrade/myapi.git
cd myapi
docker compose up -d --build
```

Open **http://127.0.0.1:8080** — that is the admin panel. On your own
PC no tunnel is needed: the port already listens on your machine's
loopback only, nothing leaves toward the internet.

Connect a local Ollama (if it is installed on the same PC):
**Providers → Add provider** → the **Ollama** preset card. By default
the preset suggests `http://127.0.0.1:11434`, but inside a container
`127.0.0.1` is the container itself, not your PC. Replace `127.0.0.1`
with `host.docker.internal`, so it reads
`http://host.docker.internal:11434` (this exact address is shown in
the hint under the field). Press **Test** (you should see a response
time in ms), then **Sync models** — the list is pulled in, and chat
works end to end already.

LM Studio (`http://host.docker.internal:1234/v1`) and vLLM connect
the same way, through their own cards.

---

### Scenario 4 · Without Docker (Linux + systemd)

The classic install, straight onto a server or a home Linux box:

```bash
git clone https://github.com/bearstrade/myapi.git
cd myapi
bash deploy/install.sh
```

You need `python3 git screen curl` and systemd (usually all present).
The installer interactively asks for a port (default 8800), generates
a `myapi.env` with secrets, installs a systemd unit that brings the
service up on boot, and starts the proxy in `screen`. A quick check:

```bash
systemctl --user status myapi
curl http://127.0.0.1:8800/health
```

Live logs: `screen -r myapi` (to leave: Ctrl+A, then D).

For access from the internet, put your own host nginx in front using
the template
[deploy/nginx/myapi-public.conf](deploy/nginx/myapi-public.conf)
(see scenario 2), pointing it at port **`8800`** instead of the
container's `8082`. HTTPS without Docker is configured the standard
way — on the host nginx with a Let's Encrypt certificate
(`certbot --nginx` or `certbot certonly --webroot`). The
`deploy/ssl/setup-duckdns.sh` script is designed for the Docker
setup only. Updates go through the **Update** button in the admin
panel (Settings → Operations).

## 🧭 First 5 minutes: provider → key → client

Open the admin panel (`http://127.0.0.1:8080` — through the tunnel or
locally). Then four short steps.

### 1. Add a provider

**Providers → Add provider.** The dialog shows a collapsible catalog
of 17 presets: **Custom** (any OpenAI-compatible URL), local
**Ollama / LM Studio / vLLM**, cloud **OpenRouter** (plus a separate
**OpenRouter-free** with free models only), **OpenAI**, **Z.ai** and
**Z.ai Coding Plan**, **Groq**, **DeepSeek**, **Mistral**,
**Together**, **xAI (Grok)**, **Fireworks**, **Cerebras**,
**SambaNova**. A preset fills in the address and a memo with "where
are the docs" and "where do I get a key" links — no googling needed;
the cards come with brand logos out of the box (you can upload your
own avatar later, and it always wins).

The **Load list** button pings the provider and shows the live model
catalog **with checkboxes**: tick the ones you want — they become the
model list and are immediately allowed to keys.

### 2. Issue a key

**Keys → Issue key.** Set the budgets — how many tokens may be spent
on input and on output (spending and the remaining amount are visible
in the panel). The key text `myapi-…` is shown **once** — copy it
right away; the database stores only its hash.

### 3. Connect a client

Checking the model list (`GET /v1/models`):

```bash
curl https://my-proxy.duckdns.org/v1/models \
  -H "Authorization: Bearer myapi-YOUR-KEY"
```

A streaming chat — chunks print as they are generated:

```bash
curl -N https://my-proxy.duckdns.org/v1/chat/completions \
  -H "Authorization: Bearer myapi-YOUR-KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "qwen2.5:0.5b", "stream": true,
       "messages": [{"role": "user", "content": "Hi!"}]}'
```

(instead of `qwen2.5:0.5b`, use a model from your own list).

**Python (official OpenAI SDK):**

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://my-proxy.duckdns.org/v1",
    api_key="myapi-YOUR-KEY",
)
answer = client.chat.completions.create(
    model="qwen2.5:0.5b",
    messages=[{"role": "user", "content": "Hi!"}],
)
print(answer.choices[0].message.content)
```

**Open WebUI:** Settings → Connections → OpenAI API:
Base URL `https://my-proxy.duckdns.org/v1`, API Key `myapi-…` —
models are picked up automatically.

**Cursor / Cline / Continue:** in the settings choose the
"OpenAI-compatible" provider (or "OpenAI API Key"), enter the same
Base URL `https://my-proxy.duckdns.org/v1`, your `myapi-…` key and a
model name.

Locally the address is the same, no domain: `http://127.0.0.1:8080/v1`.

### 4. Give a friend or colleague access

**Users → Add user:** pick a login, generate the password with the
button (**Generate / Show / Copy** — it is visible only to you).
Assign a key to the user — and that is it: the person opens
`https://my-proxy.duckdns.org/portal/` and sees **only** their own
keys and their own usage. There is nothing they can reconfigure or
break.

- Changing a password (or disabling the user) instantly closes all
  their active sessions — on every device.
- The login is protected against brute force: after a series of
  failed attempts there is a temporary lockout with an honest
  countdown (an HTTP `429` answer).

## 🔧 Maintenance

What is left is a little routine: updates, copies, logs.

### Updating

**Docker without built-in SSL** (scenarios 2 and 3):

```bash
git pull && docker compose up -d --build
```

**Docker with HTTPS / DuckDNS enabled** (scenario 1) — always with
both compose files, otherwise the rebuild drops ports 80/443 and the
`./var/nginx/` mount:

```bash
git pull && docker compose -f docker-compose.yml -f deploy/ssl/docker-compose.ssl.yml up -d --build
```

The database, the secrets and the SSL config (`./var/nginx/`) survive
the rebuild (when the container is replaced, active requests finish
within the Docker stop timeout).

**Without Docker:** the **Update** button in the admin panel
(Settings → Operations) — the server pulls the fresh tag itself,
lets active requests finish and soft-restarts in place.

### Backups

A backup is four small files/folders:

| What | Where (Docker) | Where (without Docker) |
|---|---|---|
| Database: keys, users, usage | volume `myapi_var` → `/app/var/myapi.db` | `var/myapi.db` |
| Secrets (the encryption key) | volume `myapi_env` → `/app/myapi.env.d/myapi.env` | `myapi.env` |
| SSL config (if HTTPS is on) | `./var/nginx/` on the host | your nginx config |
| DuckDNS token (if used) | `duckdns.env` | — |

(Let's Encrypt certificates in Docker live in the `myapi_letsencrypt`
volume; when moving house you can either back them up following
[deploy/ssl/README_RU.md](deploy/ssl/README_RU.md), or re-issue them
in a minute with another `setup-duckdns.sh --production`.)

A safe copy of the **live** database and the encryption key (an
online backup — no need to stop the server):

```bash
# Docker — the database (removing the temp file from the volume) and myapi.env:
docker exec myapi python3 -c \
  "import sqlite3 as s; s.connect('/app/var/myapi.db').backup(s.connect('/app/var/myapi-backup.db'))"
docker cp myapi:/app/var/myapi-backup.db ./myapi-backup.db \
  && docker exec myapi rm -f /app/var/myapi-backup.db
docker cp myapi:/app/myapi.env.d/myapi.env ./myapi.env.backup \
  && chmod 600 ./myapi.env.backup

# without Docker (inside the project folder):
python3 -c "import sqlite3 as s; s.connect('var/myapi.db').backup(s.connect('myapi-backup.db'))"
cp myapi.env myapi.env.backup && chmod 600 myapi.env.backup
```

Restoring the database: stop the server (`docker compose down` or
`systemctl --user stop myapi`), put `myapi.db` back (with Docker —
run `docker compose up -d`, copy the file with
`docker cp ./myapi-backup.db myapi:/app/var/myapi.db`, then
`docker compose restart myapi`) and start it again.

> ⚠️ **Lost your `myapi.env`?** Not a catastrophe, but the provider
> secrets in the database will not decrypt. Open each provider in the
> admin panel and enter its key again — it will be written under the
> new encryption key. Access keys, users and statistics are unharmed.
> Treat `myapi.env` like a password: in the long run it is easier not
> to lose it.

### Logs and diagnostics

```bash
docker compose logs -f       # Docker: startup + nginx
docker logs -f myapi         # the same, by container name
tail -f var/log/myapi.log    # the proxy log (rotated at 10 MB)
screen -r myapi              # without Docker (to leave: Ctrl+A, D)
```

## 🩺 Common problems (Troubleshooting)

**`docker-compose` crashes with `KeyError: 'ContainerConfig'`.**
That is the old compose v1 (command with a dash) together with a new
Docker Engine. Use `docker compose` — v2, with a space; it ships with
any current Docker.

**Ollama on the host is unreachable from the container.** Inside a
container `127.0.0.1` is the container itself. Use
`http://host.docker.internal:11434` (the compose file already sets it
up). If that does not help, check the host firewall:

```bash
docker exec myapi curl -s -o /dev/null -w '%{http_code}\n' \
  http://host.docker.internal:11434      # 200 expected
```

**Port 80/443 is already taken by another site.** Do not touch it:
point the existing proxy at the myapi port **`127.0.0.1:8082`** (the
fail-closed public entrance) — your site keeps running, see scenario
2. Template:
[deploy/nginx/myapi-public.conf](deploy/nginx/myapi-public.conf).

**The answer arrives in one lump at the end, not token by token.**
Something on the way is buffering the stream. On an external nginx:
`proxy_buffering off;` and `gzip off;` for `/v1/chat/completions`. In
Caddy: `flush_interval -1`. Behind Cloudflare: disable caching and
minification for the API path. myapi itself and the built-in nginx
stream without buffering (they mark responses
`X-Accel-Buffering: no`).

**`429 Too Many Requests` when logging into the portal.** The
brute-force protection fired (per IP + login). Wait — the lockout is
temporary and the countdown is honest; or reset that user's password
in the admin panel: it clears the login lockout immediately (the IP
lockout expires on its own timer).

**Let's Encrypt will not issue a certificate.** Check: the A record
points at the server's IP (the script updates it for you, but the
first DNS propagation may take 15–20 minutes); port 80 is open in the
firewall and not taken by another service; the server has a public IP
(behind NAT issuance is impossible). For rate-limit-free testing —
`--staging`.

**The model answers slowly / drops long generations.** Timeouts: 300
seconds by default and 600 seconds on `/v1/chat/completions` (both in
the proxy and in the nginx profiles). If a model thinks longer than
that, it is the hardware or the provider; the proxy waits up to those
limits.

## 📚 Detailed guides by file

| File | About |
|---|---|
| [deploy/docker/README_RU.md](deploy/docker/README_RU.md) *(in Russian)* | the Docker image from the inside: entrypoints, volumes, the SSE profile, management |
| [deploy/ssl/README_RU.md](deploy/ssl/README_RU.md) *(in Russian)* | HTTPS: DuckDNS + Let's Encrypt — renewal, IP change, rollback |
| [deploy/nginx/README_RU.md](deploy/nginx/README_RU.md) *(in Russian)* | nginx templates: the full entrance and the public fail-closed one |
| [myapi.env.example](myapi.env.example) | environment variables (for installs without Docker) |
| [LICENSE](LICENSE) | MIT |

## ⚠️ Limitations

- One process + SQLite — personal or family scale: tens of requests
  per second are easy, thousands are not.
- The admin panel has no password (by design): keep it on loopback
  only (SSH tunnel / VPN). Only the fail-closed public contour faces
  outward.
- Chat history is not stored: the proxy is transparent — request →
  answer → token accounting.

## 🙋 Mini-FAQ

**Why does the admin panel have no password — is that safe?**
Because it is unreachable from the internet: the port listens on
loopback only, and what faces outward is a strictly limited
allowlist. As long as the tunnel/VPN is your only way in, no password
is needed. An exposed admin port on the internet is the one real
taboo.

**How is this different from LiteLLM / OneAPI?**
It is a **personal** tool: one SQLite file, zero dependencies, no
configuration magic. A panel that is pleasant to open, statistics
that are pleasant to read. Exactly one problem, solved all the way.

**Where do the token counts in the statistics come from? Does it
lie?**
The provider returns usage in every response — myapi records the fact
honestly: input, output, cache reads (cache counts as input, same as
OpenAI).

**Can two providers offer the same models?**
Yes. A key can be limited to a list of allowed models — other
people's models stay invisible to it.

**What is "OpenRouter-free"?**
A preset that, after every sync, keeps only the models with a zero
price (filtered by catalog prices, not by name). The list lives its
own life: re-synced about every 6 hours, and a model that became paid
slides out of the card on its own, while the key gets an honest
`403 model_not_allowed` instead of a paid request.

## 🤝 Contributing and license

Found a bug or want an improvement — issues are welcome; PRs are
welcome too. Test run: `python3 -m unittest discover -s tests`.

Licensed under [MIT](LICENSE). Made with care for privacy.
