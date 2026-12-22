# home

Master architecture source of truth for my personal homelab and the live infrastructure repository for the `db-pi` data host. It documents the full multi-node setup (`db-pi`, `gug`, `imac-console`, client access, and isolation boundaries) while keeping `db-pi` runtime definitions in this public repository and standalone companion apps (such as `coach-dash`) in separate private repositories on `gug`.

> **For LLMs & web assistants:** Same-origin GitHub Pages endpoints (single-hop bundles + file index):
> - <https://kevos98.github.io/home/llms.txt> (file index with same-origin `raw/` mirror URLs)
> - <https://kevos98.github.io/home/llms-docs.txt> (all orientation & architecture docs concatenated, single hop)
> - <https://kevos98.github.io/home/llms-full.txt> (full repository concatenated, single hop)
> - <https://kevos98.github.io/home/llms-docs.html> (HTML mirror for browsers & static crawlers)
> - Optional CLI fallback: <https://raw.githubusercontent.com/KevOS98/home/main/llms.txt>

## Architecture Overview (Current State)

- **`db-pi` (Data & MCP Host — keep boring):** Raspberry Pi 4 (4 GB RAM, 64-bit Raspberry Pi OS Lite, microSDXC) running Docker Compose (`webdav` Tailscale-only, `coach-mcp` / `hlog mcp` + read-only `GET /api/snapshot`, `vault-mcp`, and outbound `cloudflared` tunnel) with shared OAuth 2.1 + static Bearer auth. Stores SQLite + Obsidian vault files under `/srv/selfhost/data/`, pulls updates via `scripts/auto-deploy.sh` (`systemd` timer), runs nightly `backup.sh` (`03:00` cron), and refreshes non-secret context snapshots via `export-context.sh` on deploy or on demand. No coding agents or agent SSH run on `db-pi`.
- **`gug` (24/7 Bare-Metal Agent Host, Companion Services & TV Console):** Raspberry Pi 4 (8 GB RAM, 64-bit Debian 13 trixie, 128 GB microSDXC) running bare-metal coding agent harnesses (`pi`, `codex`, Antigravity) under a scoped PR-only GitHub bot identity, plus:
  - **`coach-dash` (`127.0.0.1:3001`, Tailscale Serve `/coach`):** Standalone private repo (`~/dev/coach-dash/` source → `~/.local/share/coach-dash/` runtime, secrets in `~/.config/coach-dash/env`, pull-based `coach-dash-autodeploy.timer`) consuming `coach-mcp`'s `GET /api/snapshot` endpoint via a dedicated read-only `COACH_DASH_TOKEN`.
  - **`voice-bridge` (`127.0.0.1:8787`, Tailscale Serve `/voice`):** Zero-dependency Node.js Voice-to-Pi bridge (`~/services/voice-bridge/`) routing authenticated `POST /prompt` requests into `pi` inside `tmux` session `TV` (with optional `POST /reply` / Signal delivery via a `pi` extension).
  - **Living-room TV console:** X11 + `i3` + GPU-accelerated `kitty` driving an LG TV over HDMI (`1920x1080@60`, Full RGB, no DPMS blanking, HDMI-CEC power), auto-attaching to `tmux` session `TV` (`btop` / voice panes) with a floating hotkey overlay.
- **`imac-console` (Always-On Kitchen Monitor Console):** Repurposed 2010 iMac running minimal Debian (`netinst`) with a mirrored `i3` config matching `gug`. Acts as an always-on kitchen display showing `btop` of `gug` (attaching over SSH to `gug`'s `tmux` session `monitor`) and provides a secondary terminal for interactive SSH sessions to `gug` and `db-pi`.
- **Access, Clients & Isolation Boundaries:**
  - SSH into `gug` and `db-pi` originates only from my personal macOS workstation (M3 Max) and `imac-console`; nothing SSHes into the personal macOS workstation.
  - **Inbound-only Tailscale Grants on `gug`** prevent coding agents on `gug` from initiating tailnet connections or device-hopping to `db-pi`, `imac-console`, or personal devices.
  - Mobile clients (iOS/Android) use Tailscale-only WebDAV Obsidian sync, Tailscale Serve (`/coach`, `/voice`), and public Cloudflare Tunnel MCP endpoints (OAuth 2.1).
  - Planned expansions (LG webOS TV control, home lighting, TTS, proactive vault maintenance, additional standalone `gug` apps, and `db-pi` SSD migration) are tracked in `ROADMAP.md`: <https://kevos98.github.io/home/raw/ROADMAP.md.txt>

## Repository Layout

| Path | Purpose | Synced to `db-pi`? |
| :--- | :--- | :--- |
| `docker-compose.yml` | Core data-host stack (`webdav`, `coach-mcp`, `vault-mcp`, `cloudflared`) | Yes |
| `services/coach-mcp/` | Health-coaching FastMCP server (`hlog mcp`), SQLite WAL v4 schema, `/api/snapshot` | Yes |
| `services/vault-mcp/` | Plain-file Obsidian vault FastMCP server | Yes |
| `shared/mcp_oauth.py` | Shared OAuth 2.1 + PKCE + static Bearer auth provider | Yes |
| `scripts/` | `auto-deploy.sh` (pull-based deploy), `backup.sh` (nightly backup), and `export-context.sh` | Yes |
| `systemd/` | Example `systemd` service/timer units for `db-pi` pull-based auto-deploy | No |
| `tests/` | Unit, concurrency, `llms.txt` same-origin parity, and Pages builder tests (`pytest` against `/tmp/*.db`) | No |
| `tools/build_pages.py` | Stdlib static site builder producing `llms-docs.txt`, `llms-full.txt`, HTML mirrors, `sitemap.xml`, `robots.txt`, and `raw/*.txt` | No |
| `docs/` | Full homelab topology (`homelab-context.md`), setup/git runbook (`deployment.md`), coach skill (`coach-skill.md`) | No |
| `ROADMAP.md` | Single source of truth for rollout status and planned next steps | No |
| `AGENTS.md` | Repository rules, MCP invariants, and session workflow footing | No |
| `.github/workflows/ci.yml` | GitHub Actions CI (`py_compile`, Compose YAML check, `pytest`, `bash -n`) | No |
| `.github/workflows/pages.yml` | GitHub Actions workflow deploying same-origin LLM bundles and HTML mirrors to GitHub Pages | No |
| `.env.example` | Parameterized template for `/srv/selfhost/.env` on `db-pi` | No |
| `.gitignore` | Git exclusions for secrets (`.env`), DBs, `data/`, `_site/`, and local tooling | No |
| `llms.txt` | CI-checked literal same-origin URL file index for LLMs | No |

## Quickstart

1. Copy `.env.example` to `/srv/selfhost/.env` (`chmod 600`) on `db-pi.local` and fill in your domain, `VAULT_SUBDIR`, Cloudflare tunnel token, and auth secrets.
2. See [docs/deployment.md](docs/deployment.md) (<https://kevos98.github.io/home/raw/docs/deployment.md.txt>) for full `db-pi`, polyrepo companion app conventions, CI/branch-protection, and git/PR workflow instructions.
3. Bootstrap the pull-based auto-deploy timer on `db-pi.local` (see `docs/deployment.md`).

## Local Testing & CI

```bash
# One-time .venv bootstrap (matches .github/workflows/ci.yml)
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r services/coach-mcp/requirements.txt pytest

# Full CI-parity checks (tests use /tmp/*.db and enforce llms.txt same-origin parity with git-tracked files)
find services shared tools -name '*.py' -exec python3 -m py_compile {} +
python3 -c "import yaml; yaml.safe_load(open('docker-compose.yml'))"
.venv/bin/pytest -q
bash -n scripts/*.sh
```

## Extending the Repo

- **Add a new `db-pi` MCP service:** Create `services/<name>/` (`Dockerfile` with `COPY *.py .`, pinned `requirements.txt`, `server.py` preserving `build_oauth_config()`, `register_login_route()`, `TransportSecuritySettings(enable_dns_rebinding_protection=False)`, `GET /health`, Uvicorn `proxy_headers=True, forwarded_allow_ips="*"`, and returning `dict` from every FastMCP tool). Add it to `docker-compose.yml` on `mcp-net` with `PYTHONPATH: /app:/app/shared`, the `:ro` `shared/` bind-mount, `tmpfs: [/tmp]`, `mem_limit`, and a `/health` healthcheck.
- **Add a new companion UI/app (polyrepo):** Create a standalone repo on `gug` under `~/dev/<name>/` (private when personal/app-specific) deploying into a decoupled runtime directory `~/.local/share/<name>/`, with secrets in `~/.config/<name>/env`, exposed over Tailscale Serve, and authenticating against `db-pi` with a dedicated read-only or scoped token rather than full read/write credentials.
- **Keep the index current:** Update `llms.txt` whenever files are added, moved, or removed — `tests/test_llms_txt.py` enforces full tracked-file coverage and visible literal same-origin GitHub Pages `raw/` URLs in `pytest`/CI.
