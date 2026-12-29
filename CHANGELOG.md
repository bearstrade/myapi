# Changelog

All notable changes to **myapi** — a personal, OpenAI-compatible
gateway with per-key token budgets, usage statistics and a clean
admin panel.

The format loosely follows [Keep a Changelog](https://keepachangelog.com/);
dates are release dates.

## 0.5.2 — 2026-12-29

- In Docker deployments the admin **Update** button now works: tags are
  fetched and checked out inside the container (the image ships the
  repository on purpose) and the server restarts gracefully in place.
  If infrastructure files (`Dockerfile`, `deploy/`, `docker-compose.yml`)
  changed under the target tag, the upgrade honestly refuses and lists
  the files with a copyable host-side rebuild command.
- Installs without a configured `origin` remote fall back to the public
  repository URL automatically.
- Notification toasts moved to the bottom-right corner (no longer cover
  the language switcher) and gained a close button.
- New: an **AI-agent install playbook** — copy one link
  (`AGENT_INSTALL.md` / `AGENT_INSTALL_RU.md`), send it to your agent,
  answer a few questions, and it installs everything itself. Linked
  from both READMEs.
- READMEs now include screenshot galleries (English and Russian) and a
  demo-data generator lives in the repository history for future shots.

## 0.5.1 — 2026-12-29

- `HEAD` requests are now supported the way monitors expect: `/health`
  answers 200 with the exact GET headers and no body, static files
  answer with the same ETag/304 semantics as GET, and API paths answer
  the canonical JSON error instead of a bare server page.
- Non-API paths answer `POST`/`PATCH`/`DELETE` with the same canonical
  JSON error shape as the API (previously a bare HTML page).
- Stricter secret masking: short secrets show a bare `…` marker and
  never reveal trailing characters.
- Streaming: empty upstream `data:` keep-alive lines are no longer
  re-emitted to clients (non-empty events still pass through
  verbatim); the drain path now releases sockets deterministically.
- Hardening after an independent review: a key can no longer be
  silently re-activated from the revoked state through the low-level
  status helper; test suites degrade to informative skips in
  constrained environments instead of failing.

## 0.5.0 — 2026-12-19

- New OpenAI-compatible endpoint: `GET /v1/models` (Bearer key).
- Instant portal session revocation: changing a user's password or
  disabling the user immediately closes all their active sessions on
  every device (database migration v8).
- Brute-force protection for the portal login: a temporary lockout
  with an honest countdown after repeated failed attempts
  (`429` + `Retry-After`), spoofing-resistant `X-Real-IP` /
  `X-Forwarded-Proto` handling behind a reverse proxy, `Secure`
  cookies over HTTPS.
- Nicer user management in the admin panel: show/hide + password
  generator + copy, editable display names, "Last seen" activity,
  lockout badges.
- Streaming robustness: low-latency socket writes, one chunk per
  write, quiet client-disconnect handling, a 600 s read timeout for
  long model generations.
- Deployment: fail-closed public contour on 443/8082 (the admin panel
  stays loopback-only, reachable via SSH tunnel), persistent SSL
  config in `./var/nginx/`, a safe bootstrap mode before the
  certificate exists, `docker compose` v2 everywhere, fixed certbot
  renewal entrypoint, log rotation for `var/log/myapi.log`; the
  Operations page is Docker-aware (shows the right upgrade command
  for the current install).

## 0.4.2 — 2026-11-24

- The built-in **Update** button now guarantees the server actually
  runs the new version after the restart (previously an update right
  after a start could leave the old code running).
- Provider key error handling consolidated in one place (no behavior
  change).
- Fixed a rare flaky test (roughly 1 run in 300).

## 0.4.1 — 2026-11-23

- Fixes after an independent audit of 0.4.0: the portal
  "try this model" button works with providers whose API keys are
  stored encrypted; no duplicated lines in the server log; export and
  proxy responses are sent with no-store; documentation matches the
  behavior; pages are no longer overwritten by stale late responses.
  (The v0.4.0 tag was moved to the final commit of that release
  branch — same code, minus three internal letters.)

## 0.4.0 — 2026-11-22

- One-click provider presets: 17 cards (Custom, local Ollama /
  LM Studio / vLLM, OpenRouter plus a separate OpenRouter-free,
  OpenAI, Z.ai and Z.ai Coding Plan, Groq, DeepSeek, Mistral,
  Together, xAI, Fireworks, Cerebras, SambaNova) with an editable
  base URL, docs/API-key hints and brand logos.
- OpenRouter-free: free models are picked by catalog price (not by
  name) and re-checked in the background roughly every 6 hours — a
  model that became paid quietly disappears from the card, and the
  key gets an honest `403 model_not_allowed` instead of silent
  billing.
- Provider avatars (png/svg, with SVG sanitization) and model
  selection with checkboxes straight from the live catalog (up to
  1000 models).

## 0.3.0 — 2026-11-17

- One-command installer for bare Linux (systemd user units,
  auto-start, health probe), Docker packaging (data and secrets
  survive rebuilds; in-app upgrade by tags), an HTTPS pipeline
  (DuckDNS + Let's Encrypt, 90-day certificates, automatic renewal)
  and nginx reverse-proxy templates.
- UI usability pass: a Settings revision, compact tables with smart
  scrolling, mobile-friendly layouts.
- First public-facing release: a beginner-friendly README with
  walkthroughs and FAQ, MIT license.

## 0.2.0 — 2026-11-15

- User portal: login, **My keys** (with frozen keys visible),
  **My usage**, Help — strict server-side isolation, a user only ever
  sees their own keys and statistics.
- Admin user management: create users, assign keys, freeze/unfreeze,
  delete archived keys; CSV/JSON export.
- External providers configured via environment variables; optional
  Russian UI localization (enabled by an admin toggle); mobile
  responsiveness; model management (Test / Sync / allowed-model
  lists).

## 0.1.0 — 2026-11-12

- First release: a personal mini-proxy to OpenAI-compatible APIs
  (Ollama first) — Bearer keys with separate in/out token limits
  (cache reads count as input), atomic usage accounting, and a full
  admin UI (Dashboard / Keys / Providers / Usage / Settings).
