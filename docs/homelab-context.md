# home — Homelab Architecture & Operations Record

This document captures the full host topology, network/auth boundaries, invariants, and live baseline for the homelab — serving as the master architecture record for `db-pi`, `gug`, `imac-console`, and client access that is not visible from the code alone. For rollout status and next steps, see [`ROADMAP.md`](../ROADMAP.md).

## 1. Hardware, OS, and Host Roles

- **Data Host (`db-pi`):** Raspberry Pi 4 Model B (4 GB RAM, 64-bit Raspberry Pi OS Lite aarch64, PUID/PGID `1000` by default), booting from microSDXC. Keep `db-pi` boring and dedicated to data hosting (no coding agents or agent SSH access on `db-pi`).
- **Companion Agent, Services & TV Console Host (`gug`):** Raspberry Pi 4 Model B (8 GB RAM, 64-bit Debian 13 trixie aarch64, 128 GB microSDXC), 24/7 bare-metal agent runtime and homelab orchestration host. Runs coding agent harnesses (`pi`, `codex`, Antigravity) under a scoped PR-only GitHub bot identity (talking to `vault-mcp` and GitHub over HTTPS, strictly isolated from `db-pi` via inbound-only Tailscale Grants with no SSH or direct DB access), plus:
  - **`coach-dash` (`127.0.0.1:3001`, Tailscale Serve `/coach`):** Standalone private repo (`~/dev/coach-dash/` source → `~/.local/share/coach-dash/` runtime, secrets in `~/.config/coach-dash/env`, pull-based `coach-dash-autodeploy.timer`) consuming `coach-mcp`'s `GET /api/snapshot` via dedicated `COACH_DASH_TOKEN`.
  - **`voice-bridge` (`127.0.0.1:8787`, Tailscale Serve `/voice`):** Zero-dependency Node.js Voice-to-Pi bridge (`~/services/voice-bridge/`) routing authenticated `POST /prompt` requests into `pi` inside `tmux` session `TV` (with optional `POST /reply` / Signal delivery via a `pi` extension).
  - **Living-room TV console:** X11 + `i3` + GPU-accelerated `kitty` driving an LG TV over HDMI (`1920x1080@60`, Full RGB, no DPMS blanking, HDMI-CEC power), auto-attaching to `tmux` session `TV` (`btop` / voice panes) with a floating hotkey overlay.
  - **Planned orchestration scope:** LG webOS TV control, home lighting, TTS, proactive vault maintenance, additional companion web UIs, and other backends.
- **Kitchen Monitor Console (`imac-console`):** Repurposed 2010 iMac running minimal Debian (`netinst`) with a mirrored `i3` config matching `gug`. Sits in the kitchen as an always-on display showing `btop` of `gug` (attaching over SSH to `gug`'s `tmux` session `monitor`) and provides a secondary terminal for interactive SSH sessions to `gug` and `db-pi`.
- **Primary Clients & SSH Access:** SSH into `gug` and `db-pi` originates only from the personal macOS workstation (M3 Max) and `imac-console`; nothing SSHes into the personal macOS workstation. Mobile clients (iOS/Android) access Obsidian WebDAV sync (Tailscale-only), Tailscale Serve companion routes (`/coach`, `/voice`), and public Cloudflare Tunnel MCP endpoints (OAuth 2.1).
- **Host Baseline & Security (`db-pi`):** Public-key SSH (`<user>@db-pi.local` — all host connections must include `.local`), Tailscale SSH (`tailscale up --ssh`), MagicDNS + HTTPS certs, `unattended-upgrades` enabled, `ufw` default deny incoming (allow `22/tcp` IPv4 and IPv6 from anywhere; agent host never runs on or connects via SSH to `db-pi`).
- **microSD Wear Discipline (`db-pi`):** zram RAM swap (no `/var/swap`), `/etc/systemd/journald.conf.d/ram.conf` (`Storage=volatile`, `RuntimeMaxUse=64M`), `/etc/docker/daemon.json` (`"log-driver": "journald"`), and container `tmpfs: [/tmp]`. Both host `/tmp` (`backup.sh` staging) and `/dev/shm` (`export-context.sh` staging) are `tmpfs` (~1.9 GiB RAM-backed each on the 4 GB Pi), so backup and snapshot staging incur zero microSD wear (monitor total vault + DB size against the ~1.9 GiB `/tmp` ceiling until SSD migration). Avoid chatty disk loggers.
- **Expected Quirk:** `docker stats` showing `0B / 0B` is harmless/expected when memory cgroups are disabled on Raspberry Pi OS.

## 2. Remote Directory Layout (`${SELFHOST_DIR}`, default `/srv/selfhost/`, owned `${PUID}:${PGID}`)

```text
/srv/selfhost/
├── data/                       # NOT synced to local git repo
│   ├── coach/coach.db          # SQLite (WAL, synchronous=NORMAL, busy_timeout=5000)
│   ├── oauth/                  # chmod 700, 1000:1000 (coach.db & vault.db OAuth state)
│   └── vault/${VAULT_SUBDIR}/  # Symmetric plain-file Obsidian vault
├── shared/                     # Synced (bind-mounted :ro into MCP containers)
│   └── mcp_oauth.py            # Shared SingleUserSQLiteOAuthProvider
├── services/                   # Synced
│   ├── coach-mcp/              # Dockerfile, requirements.txt, *.py
│   └── vault-mcp/              # Dockerfile, requirements.txt, *.py
├── scripts/                    # Synced
│   ├── auto-deploy.sh          # Pull-based auto-deploy (systemd timer, zero-write no-op)
│   ├── backup.sh               # Nightly 03:00 off-box backup to BACKUP_RCLONE_REMOTE
│   └── export-context.sh       # Exports non-secret live snapshot to EXPORT_RCLONE_DEST (run after deploy or on demand)
├── .auto-deploy-sha            # Written by auto-deploy.sh (last deployed commit SHA)
├── docker-compose.yml          # Synced
└── .env                        # chmod 600 — NEVER synced, exported, or backed up to docs
```
*(Read-only checkout for `scripts/auto-deploy.sh` lives separately at `/srv/selfhost-repo/`, outside `/srv/selfhost/`.)*

## 3. Networking, Routing, and Auth Planes

All app containers run as `${PUID}:${PGID}`, mount `tmpfs: [/tmp]`, and use `restart: unless-stopped`:

- **Tailscale Agent Isolation (`gug` Inbound-Only Grants):** Tailscale Grants apply an inbound-only filter to `gug`, blocking agent-initiated outbound tailnet connections and preventing device hopping to `db-pi`, `imac-console`, or personal devices.
- **Companion Services Plane (`gug` Tailscale Serve):** Tailnet-only HTTPS proxying `/coach` → `127.0.0.1:3001` (`coach-dash`) and `/voice` → `127.0.0.1:8787` (`voice-bridge`).
- **Private Sync Plane (Tailscale-only):** Obsidian on desktop/mobile (`sync-engine`, Asymmetric Storage OFF) syncs over tailnet-only Tailscale Serve HTTPS (`:443`) proxying to `webdav` (`rclone/rclone:latest` on `127.0.0.1:8080`, `--dir-cache-time 1s` so external disk edits appear immediately). `webdav` mounts the parent directory `${SELFHOST_DIR}/data/vault:/data/vault` because Obsidian `sync-engine` targets `baseDirectory: "${VAULT_SUBDIR}/"` (preventing double-nesting), whereas `vault-mcp` mounts `${SELFHOST_DIR}/data/vault/${VAULT_SUBDIR}:/data/vault` directly. **Never expose WebDAV publicly.**
- **Public MCP Plane (Cloudflare Tunnel):** `cloudflared` dials out on isolated Docker bridge `mcp-net` (zero open router or `ufw` ports) to non-root FastMCP containers on internal port `8000`.

| Public Hostname (`.env`) | Internal Target | Auth Layer |
| :--- | :--- | :--- |
| `${COACH_PUBLIC_BASE_URL}` (`https://coach.<your-domain>`) | `http://coach-mcp:8000` | In-container OAuth 2.1 + static Bearer (`MCP_BEARER_TOKEN` on `/mcp`); dedicated read-only Bearer (`COACH_DASH_TOKEN` on `/api/snapshot`); Cloudflare Access OFF |
| `${VAULT_PUBLIC_BASE_URL}` (`https://vault.<your-domain>`) | `http://vault-mcp:8000` | In-container OAuth 2.1 + static Bearer (`MCP_BEARER_TOKEN`); Cloudflare Access OFF |

- Every MCP server exposes unauthenticated `GET /health` (`ok`) and authenticated `/mcp` (RFC 9728 discovery, DCR `/register`, PKCE S256, passphrase-gated `/login`, plus static Bearer fallback for curl/local agents).
- `shared/mcp_oauth.py` enforces per-IP `/login` exponential backoff (`LoginRateLimiter`), a global sliding-window DCR rate limit (`SlidingWindowRateLimiter`, 10 req/hour — not a hard total client-count cap), and 90-day client pruning. **Both rate limiters are in-memory only and reset on container restart.**
- `coach-mcp` also exposes read-only `GET /api/snapshot` gated by a dedicated non-MCP `COACH_DASH_TOKEN` (returns `503` when unset, `Cache-Control: no-store`) to feed standalone Tailscale-served apps on `gug` (e.g., `coach-dash` at `/coach`), keeping full read/write `MCP_BEARER_TOKEN` off the dashboard host.

## 4. Hard Invariants & Gotchas

1. **Dict-only FastMCP tool returns:** FastMCP 1.x (`mcp>=1.12.0,<2`, pinned `1.30.0`) splits bare Python lists into multiple `TextContent` blocks and Gemini only surfaces the last item. **Every MCP tool must return a `dict`.**
2. **Preserve OAuth & proxy bootstrap:** Keep `build_oauth_config()`, `register_login_route()`, `TransportSecuritySettings(enable_dns_rebinding_protection=False)`, `GET /health`, and Uvicorn `proxy_headers=True, forwarded_allow_ips="*"` intact in every MCP server.
3. **Bind-mounted `shared/` requires restart:** `${SELFHOST_DIR}/shared` is mounted `:ro` into `coach-mcp` and `vault-mcp`. `docker compose up -d --build` alone will not reload edits to `shared/mcp_oauth.py`; those containers must be restarted (`scripts/auto-deploy.sh` handles this).
4. **Multi-file Python splits:** `scripts/export-context.sh` uses `*.py` globs, and both `services/coach-mcp/Dockerfile` and `services/vault-mcp/Dockerfile` use `COPY *.py .`, so splitting a service into additional `.py` modules is picked up automatically.
5. **Secret hygiene:** Never commit, log, or export `.env`, `data/oauth/`, Obsidian vault notes, personal domains/emails, or raw personal rows from `coach.db`.
6. **rclone `drive.file` scope trap:** If using Google Drive with `drive.file` scope, `rclone` can only see folders it created (e.g., `remote:pi-backups/`). Always target a file path under that folder via `rclone copyto` (never pre-existing Drive folders).
7. **Env fallbacks & `TZ` default:** `COACH_DB_PATH` falls back to `DB_PATH`, then `/data/coach/coach.db` (if `/data/coach` exists) or `/data/coach.db`. `OAUTH_DB_PATH` defaults to `/oauth/oauth.db`. `TZ` defaults to `America/Los_Angeles` across `docker-compose.yml`, `services/coach-mcp/db.py`, and `scripts/export-context.sh`.
8. **Error dict conventions:** `coach-mcp` returns `{"status": "error", ...}` while `vault-mcp` returns `{"error": ...}` (without `"status"`) — both strictly obey the dict-only tool return invariant.
9. **Sidecar tags & healthchecks:** `webdav` (`rclone/rclone:latest`) and `cloudflared` (`cloudflare/cloudflared:latest`) use unpinned `:latest` tags with no Compose `healthcheck`, and `cloudflared`'s `depends_on` does not require `condition: service_healthy`.

## 5. Backups & Local-to-Pi Workflow

- **Nightly Backups (`0 3 * * *` via user crontab):** `scripts/backup.sh` runs `PRAGMA optimize;` on `coach.db`, takes an online SQLite snapshot via `sqlite3 ... ".backup ..."` into RAM-backed `/tmp` (~1.9 GiB `tmpfs`), runs `PRAGMA integrity_check`, archives `coach.db`, `data/vault/`, `docker-compose.yml`, `services/`, `shared/`, and `scripts/` into a `.tar.gz`, uploads via `rclone copy` to `${BACKUP_RCLONE_REMOTE:-remote:pi-backups}/`, enforces `BACKUP_RETENTION_DAYS` (default `30d`), deletes temp files, alerts via `ntfy.sh` (`NTFY_TOPIC`) + optional Healthchecks.io `/fail` on failure, and pings optional `HEALTHCHECKS_PING_URL` (dead-man's switch in `.env`) on success. GCP OAuth app stays in **Production** status so refresh tokens do not expire after 7 days.
- **Context Snapshots (on deploy / on demand, not on cron):** `scripts/export-context.sh` stages a non-secret live snapshot in RAM-backed `/dev/shm` (~1.9 GiB `tmpfs`) and uploads via `rclone copyto` to `${EXPORT_RCLONE_DEST:-remote:pi-backups/db-pi-live-snapshot.md}`.
- **SQLite Restore Procedure (WAL Replay Hazard):** Never restore `coach.db` over a live WAL database. Stop `coach-mcp` first (`docker compose stop coach-mcp`), remove any existing `coach.db-wal` and `coach.db-shm` alongside `coach.db` (otherwise SQLite replays stale WAL frames onto the restored file), copy the backup into `/srv/selfhost/data/coach/coach.db` owned `1000:1000`, verify `sqlite3 /srv/selfhost/data/coach/coach.db "PRAGMA integrity_check;"` returns `ok`, then start `coach-mcp` (`docker compose start coach-mcp`).
- **Local Dev & Deploy:**
  - Coding agents run sandboxed against the local git checkout with no SSH keys, `.env`, or live DB access.
  - Put unit/concurrency tests in `tests/` and documentation in `docs/` (neither is synced to `db-pi`). Companion apps live in standalone repos on `gug` outside `home`. Test SQLite logic against temporary `/tmp/*.db` files via `.venv/bin/pytest`.
  - Pull-based auto-deploy (`scripts/auto-deploy.sh` + `systemd/selfhost-auto-deploy.{service,timer}.example`): polls public `KevOS98/home` `main` every 5 minutes via read-only HTTPS `git ls-remote` (zero microSD writes on no-op ticks, lock and failure state in `/tmp`), selectively validates/syncs/rebuilds changed paths (always restarting both `coach-mcp` and `vault-mcp` when `shared/` changes), verifies `/health`, writes `/srv/selfhost/.auto-deploy-sha`, runs `scripts/export-context.sh`, and sends `ntfy.sh` alerts on deploy or failure. See `docs/deployment.md` for 1-time bootstrap commands.

## 6. `coach-mcp` Database Contract (`coach.db`)

Fresh SQLite database (WAL, `synchronous=NORMAL`, `busy_timeout=5000`, `PRAGMA user_version = 4` with `STRICT` tables and `CHECK` bounds), `TZ` timezone (default `America/Los_Angeles`), `03:00` local waking-day cutoff (`sleep` exempt). `logged_at`, `updated_at`, and `deleted_at` store ISO-8601 timestamps with explicit UTC offset (`YYYY-MM-DDTHH:MM:SS±HH:MM`, while readers also parse legacy naive strings), and `log_date` remains the `YYYY-MM-DD` waking date. The internal container/service name is `coach-mcp`, while both the FastMCP server name and Gemini connector name are aligned as `hlog mcp`.

- **`goals`:** Append-only versioned (`id`, `goal_key`, `category`, `target_value`, `unit`, `status` Active/Archived, `set_date`, `last_reviewed`, `ended_date`, `notes`). Case-insensitive partial unique index on `(LOWER(goal_key)) WHERE status = 'Active'`, plus `(goal_key, set_date, ended_date)` index for half-open `[set_date, ended_date)` point-in-time lookups. Standard `goal_key`s include `Fiber_g`.
- **`metrics`:** 1 row/day upsert (`log_date` PK, `weight_lbs`, `other_metrics`, `updated_at`, `deleted_at`).
- **`dietary`:** Multi-row (`id`, `log_date`, `logged_at`, `meal_label`, `food_summary`, `calories_kcal`, `protein_g`, `carbs_g`, `fat_g`, `fiber_g`, `sodium_mg`, `micro_score` 0–5 or NULL for `<50 kcal` drinks, `micro_rationale`, `deleted_at`).
- **`workouts`:** Multi-row (`id`, `log_date`, `logged_at`, `start_time`, `duration_min`, `distance_mi`, `category`, `effort_rpe` 1–10, `effort_source`, `muscle_group`, `notes`, `deleted_at`).
- **`sleep`:** 1 row/morning upsert, exempt from `03:00` cutoff (`log_date` PK, `hours_slept`, `nap_hours`, `bed_time`, `wake_time`, `restfulness` 1–5, `notes`, `updated_at`, `deleted_at`).
- **`symptoms`:** Multi-row (`id`, `log_date`, `logged_at`, `symptom`, `notes`, `deleted_at`).

**11 exposed tools (connected in Gemini as `hlog mcp`):** `log_food`, `log_metrics`, `log_sleep`, `log_workout`, `log_symptom`, `delete_entry` (soft-delete), `restore_entry` (list/restore soft-deleted rows), `get_daily_summary`, `get_history`, `get_goals` (supports `as_of_date`), `set_goal`.

## 7. Live Baseline Summary

- **`db-pi` (data host):** Runs WebDAV (Tailscale-only), `coach-mcp` (v4 `STRICT` SQLite schema, 11 async `hlog mcp` tools, read-only `GET /api/snapshot` gated by `COACH_DASH_TOKEN`, per-entry `rolling_7d_avg_weight_lbs`), `vault-mcp` (7 dict-returning tools), `cloudflared`, shared OAuth 2.1 + static Bearer (`shared/mcp_oauth.py` with in-memory per-IP `/login` backoff, global sliding-window DCR rate limiting at 10 req/hour, and 90-day client pruning), pull-based `scripts/auto-deploy.sh` (`selfhost-auto-deploy.timer`), nightly `backup.sh` (`0 3 * * *` cron) with Healthchecks.io + `ntfy.sh` alerting, and on-deploy/on-demand `export-context.sh`.
- **`gug` (agent, companion & TV host):** Runs bare-metal coding agent harnesses (`pi`, `codex`, Antigravity) isolated by inbound-only Tailscale Grants; hosts standalone `coach-dash` (`~/dev/coach-dash/` → `~/.local/share/coach-dash/`, secrets in `~/.config/coach-dash/env`, `coach-dash.service` on `127.0.0.1:3001`, Tailscale Serve `/coach`, `coach-dash-autodeploy.timer`), `voice-bridge` (`127.0.0.1:8787`, Tailscale Serve `/voice`, launching `pi` in `tmux` session `TV` with optional Signal reply delivery), and the living-room LG TV console (`i3` + GPU-accelerated `kitty`, `1920x1080@60` Full RGB HDMI, no DPMS blanking, HDMI-CEC power).
- **`imac-console` (kitchen monitor console):** Repurposed 2010 iMac running minimal Debian (`netinst`) with a mirrored `i3` config matching `gug`; displays `btop` of `gug` (`tmux` session `monitor` over SSH) and provides interactive SSH sessions to `gug` and `db-pi`.
- **Single-SOT public repo:** Personal domains, usernames, and vault paths are parameterized via `.env` (`.env.example`). `tools/build_pages.py` and `.github/workflows/pages.yml` publish same-origin GitHub Pages artifacts (`llms.txt`, single-hop `llms-docs.txt` and `llms-full.txt`, crawler-friendly HTML mirrors, `sitemap.xml`, `robots.txt`, and dotfile-safe `raw/*.txt` mirrors). `README.md` prints the literal same-origin index and bundle URLs (plus an optional `raw.githubusercontent.com` CLI fallback), root `llms.txt` lists every tracked file with its bare literal same-origin `raw/` URL and a 1-line summary (no Markdown link wrapping), and `tests/test_llms_txt.py` enforces index parity and bundle output in CI. Private live host telemetry, secrets, and personal notes stay outside this repo (e.g., in Obsidian). GitHub Actions CI (`.github/workflows/ci.yml`) validates Python syntax, `docker-compose.yml` YAML, `pytest`, and shell syntax.
- **Rollout status & next steps:** Tracked exclusively in [`ROADMAP.md`](../ROADMAP.md).
