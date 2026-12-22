# home

Self-hosted homelab infrastructure repository (`home`): runs the boring `db-pi` Raspberry Pi data host (FastMCP servers with shared OAuth 2.1 + Bearer auth over Cloudflare Tunnel, Tailscale-only WebDAV Obsidian vault sync, SQLite health coaching `hlog mcp`, and nightly off-box backups). Companion web apps and orchestrations on `gug` (like `coach-dash`) live in standalone private repos under `~/dev/<app>/` and consume `db-pi` APIs over scoped tokens.

> **For LLMs & web assistants:** Start with [`llms.txt`](llms.txt) for a compact `raw.githubusercontent.com` index of every file in this repository so you only fetch what your task needs.

## Architecture Overview

- **`db-pi` (Data Host — keep boring):** Raspberry Pi 4 (4 GB RAM, microSDXC) running Docker Compose (`webdav`, `coach-mcp`, `vault-mcp`, `cloudflared`), storing SQLite + Obsidian vault files under `/srv/selfhost/data/`, running nightly `backup.sh` (`03:00` cron), and refreshing non-secret context snapshots via `export-context.sh` on deploy (or on demand). No coding agents run on `db-pi`.
- **`gug` (Companion Dashboard / Agent Host):** Raspberry Pi 4 (8 GB RAM, 64-bit Debian 13 trixie, 24/7 bare-metal agent runtime & homelab orchestration host). Hosts standalone private companion apps (`~/dev/<app>/` source → `~/.local/share/<app>/` runtime, secrets in `~/.config/<app>/env`) — starting with `coach-dash` on `127.0.0.1:3001` behind Tailscale Serve (`/coach`), which reads `coach-mcp`'s `GET /api/snapshot` endpoint via a dedicated `COACH_DASH_TOKEN`.

## Repository Layout

| Path | Purpose | Synced to `db-pi`? |
| :--- | :--- | :--- |
| `docker-compose.yml` | Core data-host stack (`webdav`, `coach-mcp`, `vault-mcp`, `cloudflared`) | Yes |
| `services/coach-mcp/` | Health-coaching FastMCP server (`hlog mcp`), SQLite WAL v4 schema, `/api/snapshot` | Yes |
| `services/vault-mcp/` | Plain-file Obsidian vault FastMCP server | Yes |
| `shared/mcp_oauth.py` | Shared OAuth 2.1 + PKCE + static Bearer auth provider | Yes |
| `scripts/` | `auto-deploy.sh` (pull-based deploy), `backup.sh` (nightly backup), and `export-context.sh` | Yes |
| `systemd/` | Example `systemd` service/timer units for `db-pi` pull-based auto-deploy | No |
| `tests/` | Unit & concurrency tests (`pytest` against `/tmp/*.db`) | No |
| `docs/` | Architecture (`homelab-context.md`), setup/git runbook (`deployment.md`), coach skill (`coach-skill.md`) | No |
| `ROADMAP.md` | Single source of truth for rollout status and planned next steps | No |
| `AGENTS.md` | Repository rules, MCP invariants, and session workflow footing | No |
| `.github/workflows/ci.yml` | GitHub Actions CI (`py_compile`, Compose YAML check, `pytest`, `bash -n`) | No |
| `.env.example` | Parameterized template for `/srv/selfhost/.env` on `db-pi` | No |
| `.gitignore` | Git exclusions for secrets (`.env`, `.deploy.env`), DBs, `data/`, and local tooling | No |
| `deploy.sh` | Temporary workstation push runner (`py_compile`, `bash -n`, `rsync`, rebuild/restart, `/health`) | Workstation only |
| `llms.txt` | Anti-bloat file index for LLMs | No |

## Quickstart

1. Copy `.env.example` to `/srv/selfhost/.env` (`chmod 600`) on `db-pi.local` and fill in your domain, `VAULT_SUBDIR`, Cloudflare tunnel token, and auth secrets.
2. See [docs/deployment.md](docs/deployment.md) for full `db-pi`, polyrepo companion app conventions, CI/branch-protection, and git/PR workflow instructions.
3. Bootstrap the pull-based auto-deploy timer on `db-pi.local` (recommended — see [docs/deployment.md](docs/deployment.md)), or run the legacy workstation push script while migrating:
   ```bash
   ./deploy.sh --dry-run
   ./deploy.sh
   ```

## Local Testing & CI

```bash
# One-time .venv bootstrap (matches .github/workflows/ci.yml)
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r services/coach-mcp/requirements.txt pytest

# Full CI-parity checks (tests use temporary /tmp/*.db files)
find services shared -name '*.py' -exec python3 -m py_compile {} +
python3 -c "import yaml; yaml.safe_load(open('docker-compose.yml'))"
.venv/bin/pytest -q
bash -n deploy.sh scripts/*.sh
```

## Extending the Repo

- **Add a new `db-pi` MCP service:** Create `services/<name>/` (`Dockerfile` with `COPY *.py .`, pinned `requirements.txt`, `server.py` preserving `build_oauth_config()`, `register_login_route()`, `TransportSecuritySettings(enable_dns_rebinding_protection=False)`, `GET /health`, Uvicorn `proxy_headers=True, forwarded_allow_ips="*"`, and returning `dict` from every FastMCP tool). Add it to `docker-compose.yml` on `mcp-net` with `PYTHONPATH: /app:/app/shared`, the `:ro` `shared/` bind-mount, `tmpfs: [/tmp]`, `mem_limit`, and a `/health` healthcheck.
- **Add a new companion UI/app (polyrepo):** Create a standalone repo on `gug` under `~/dev/<name>/` (private when personal/app-specific) deploying into a decoupled runtime directory `~/.local/share/<name>/`, with secrets in `~/.config/<name>/env`, exposed over Tailscale Serve, and authenticating against `db-pi` with a dedicated read-only or scoped token rather than full read/write credentials.
- **Keep the index current:** Update `llms.txt` whenever files are added, moved, or removed.
