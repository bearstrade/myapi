# myapi — install playbook for an AI agent

**English** · [Русский](AGENT_INSTALL_RU.md)

You are installing myapi — a personal OpenAI-compatible gateway — for
your user. Follow this playbook. Do not skip the questions step.

- Repository: <https://github.com/bearstrade/myapi>
- Full docs: [README.md](README.md) · [README_RU.md](README_RU.md) —
  if you need details beyond this playbook, go there.
- The latest version of this file is always at
  <https://raw.githubusercontent.com/bearstrade/myapi/main/AGENT_INSTALL.md>

## Step 1 — Ask your user

Ask ALL of these questions and wait for the answers before installing
anything.

1. **Where are we installing?** A home PC with Docker, a VPS on the
   internet, or a Linux machine without Docker?
2. **Is Docker with compose v2 installed?** Check with
   `docker --version` and `docker compose version` (exactly v2: the
   command has a SPACE, no dash). If it is missing, offer to install
   Docker with `curl -fsSL https://get.docker.com | sh` — and ask the
   user for permission first.
3. **If it is a VPS:** does it have a public (non-NAT) IP? Are ports
   80 and 443 free? Does the firewall allow 22, 80 and 443? If the
   user wants `ufw` configured, run
   `sudo ufw allow 22,80,443/tcp && sudo ufw enable` — after asking.
4. **Is HTTPS wanted with a free DuckDNS domain?** If yes — the user
   does this part personally: open [duckdns.org](https://www.duckdns.org),
   sign in with a GitHub account, type an invented name into the
   **add domain** field (lowercase latin letters, digits, hyphens —
   e.g. `my-proxy`, so the address becomes `my-proxy.duckdns.org`),
   then copy the **token** (the uuid at the top of the page — it is
   DuckDNS's only "password"). The subdomain and the token come from
   the user; they are not in the repository.
5. **What login and password should the portal user have?** (Or offer
   to generate a password and show it to the user exactly once.)

Do not start Step 2 until every question is answered.

## Step 2 — Pick the scenario by the answers and run the commands

Use only the commands below — do not invent flags or paths.

**Home PC or VPS with Docker** — on the target machine:

```bash
git clone https://github.com/bearstrade/myapi.git && cd myapi
docker compose up -d --build
```

The first run builds the image and starts the `myapi` container.

**Linux without Docker** (needs `python3` 3.10+, `git`, `screen`,
`curl` and systemd — usually all present):

```bash
git clone https://github.com/bearstrade/myapi.git && cd myapi
bash deploy/install.sh
```

The installer is interactive: it asks for a port (default 8800),
generates a `myapi.env` with secrets, installs a systemd unit that
brings the service up on boot, and starts the proxy in `screen`.

**VPS + HTTPS (DuckDNS)** — only after the base Docker run above,
on the server, inside the myapi folder:

```bash
bash deploy/ssl/setup-duckdns.sh --production
```

Enter the user's subdomain and DuckDNS token when the script asks; it
does the rest by itself (updates the DNS record, issues a Let's
Encrypt certificate, turns on HTTPS in the built-in nginx, installs
automatic renewal). For a first channel check there is `--staging` (a
test certificate with a browser warning, no rate limits); repeating
with `--production` replaces it with a real one.

## Step 3 — Verify

After the Docker run:

```bash
curl http://127.0.0.1:8080/health
# → {"status": "ok", ...}
```

After the no-Docker run: `curl http://127.0.0.1:8800/health`.

If HTTPS with a domain was set up — also from the internet:

```bash
curl -fsS https://DOMAIN/health                                  # → 200, "status": "ok"
curl -s -o /dev/null -w '%{http_code}\n' https://DOMAIN/         # → 404 (fail-closed)
curl -s -o /dev/null -w '%{http_code}\n' https://DOMAIN/portal/  # → 200 (user portal)
```

Anything not on the public allowlist returns `404` from the outside —
that is the intended fail-closed behavior, not a malfunction.

## Step 4 — Tell your user

- **Admin panel:** `http://127.0.0.1:8080` — it listens on the
  server's loopback only. From a laptop: run
  `ssh -L 8080:127.0.0.1:8080 user@SERVER_IP` and keep the window
  open, then open `http://127.0.0.1:8080` in the local browser. On a
  home PC no tunnel is needed.
- **User portal:** `https://DOMAIN/portal/` (locally:
  `http://127.0.0.1:8080/portal/`). Create the portal user with the
  login/password from Step 1: admin panel → **Users → Add user**; a
  generated password is shown once — the user copies it right away.
- **Keys:** issued in the admin panel → **Keys → Issue key** (token
  budgets for input and output; the key text `myapi-…` is shown once).
- **Updates:** the **Update** button in the admin panel (Settings →
  Operations), or `git pull && docker compose up -d --build`. If the
  DuckDNS HTTPS is enabled, always update with both compose files:
  `git pull && docker compose -f docker-compose.yml -f deploy/ssl/docker-compose.ssl.yml up -d --build`.

## Step 5 — Finish with the data block for your user

When everything works, print ONE copyable code block filled with the
real values, so your user can save it. Keep this exact shape — no
extra prose around it:

```
=== myapi — installation summary ===

Admin panel:     http://127.0.0.1:8080
                 SSH tunnel ONLY — run on your laptop and keep the window open:
                 ssh -L 8080:127.0.0.1:8080 user@SERVER

Portal:          <portal URL>
Portal login:    <login>
Portal password: <password>

Bearer keys:     issue and view in the admin panel → Keys
                 (the key text is shown once there — never stored in this block)

Version:         <version from the /health answer>
Update:          Docker:       git pull && docker compose up -d --build
                 host install: admin panel → Settings → Operations → Update

Docs:            https://github.com/bearstrade/myapi  (README.md / README_RU.md)
Local help:      portal → Help
This playbook:   https://raw.githubusercontent.com/bearstrade/myapi/main/AGENT_INSTALL.md

Logs:            docker compose logs -f   (Docker)  ·  tail -f var/log/myapi.log  (host install)
DuckDNS token:   not kept here — it lives in duckdns.env on the server (if HTTPS was set up)
```

Fill `<portal URL>`, `<login>`, `<password>` and the version from your
session; insert the user's real `user@SERVER` into the tunnel command.
If the portal password was generated in Step 1 and already shown once,
duplicate it here — this block is what the user keeps.

Do NOT put into the block: provider API keys, the DuckDNS token, any
`myapi.env` contents, or the Bearer key text itself (the key is shown
once in the admin panel when issued).

## Security rules for the agent

- Never publish or forward port **8080** — it is the full entrance
  including the admin panel; it must stay on loopback. External
  reverse proxies get `127.0.0.1:8082` only (see
  [README · Scenario 2](README.md#scenario-2--your-own-reverse-proxy-nginx--caddy--npm)).
- Never paste secrets or keys (`myapi.env`, the DuckDNS token, provider
  keys, `myapi-…` Bearer keys) into chat logs, screenshots or commands
  echoed anywhere.
- Anything unusual — port already taken, other people's containers,
  install or certificate errors — **STOP and ask your user**. Do not
  improvise.
- Delete nothing.
