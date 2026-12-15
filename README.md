# home

Self-hosted homelab repository (`home`): runs the boring `db-pi` Raspberry Pi data host (FastMCP servers with shared OAuth 2.1 + Bearer auth over Cloudflare Tunnel, Tailscale-only WebDAV Obsidian vault sync, SQLite health coaching `hlog mcp`, and nightly off-box backups) alongside companion apps (`apps/coach-dash/`) on a separate dashboard/agent host.

> **For LLMs & web assistants:** Start with [`llms.txt`](llms.txt) for a compact `raw.githubusercontent.com` index of every file in this repository so you only fetch what your task needs.

## Architecture Overview

- **`db-pi` (Data Host — keep boring):** Runs Docker Compose (`webdav`, `coach-mcp`, `vault-mcp`, `cloudflared`), stores SQLite + Obsidian vault files under `/srv/selfhost/data/`, and runs nightly `backup.sh` + `export-context.sh`. No coding agents run on `db-pi`.
- **Companion Host (Dashboard / Agents):** Runs `apps/coach-dash/` (zero-dependency Node.js BFF + single-file HTML/SVG UI) on `127.0.0.1:3001` behind Tailscale Serve (`/coach`), talking to `coach-mcp`'s read-only `GET /api/snapshot` endpoint via a dedicated `COACH_DASH_TOKEN`.

## Repository Layout

| Path | Purpose | Synced to `db-pi`? |
| :--- | :--- | :--- |
| `docker-compose.yml` | Core data-host stack (`webdav`, `coach-mcp`, `vault-mcp`, `cloudflared`) | Yes |
| `services/coach-mcp/` | Health-coaching FastMCP server (`hlog mcp`), SQLite WAL v4 schema, `/api/snapshot` | Yes |
| `services/vault-mcp/` | Plain-file Obsidian vault FastMCP server | Yes |
| `shared/mcp_oauth.py` | Shared OAuth 2.1 + PKCE + static Bearer auth provider | Yes |
| `scripts/` | `backup.sh` (nightly online SQLite + vault tar.gz) and `export-context.sh` | Yes |
| `apps/coach-dash/` | Companion read-only dashboard BFF (`server.mjs`) and SVG UI (`public/index.html`) | No |
| `tests/` | Unit & concurrency tests (`pytest` against `/tmp/*.db`) | No |
| `docs/` | Architecture (`homelab-context.md`), setup/git runbook (`deployment.md`), coach skill (`coach-skill.md`) | No |
| `ROADMAP.md` | Current rollout snapshot and planned next steps (auto-pull timers, PR workflow, expansion) | No |
| `.env.example` | Parameterized template for `/srv/selfhost/.env` on `db-pi` | No |
| `deploy.sh` | Syntax check + `rsync` + remote rebuild/restart + `/health` verify | Local runner |
| `llms.txt` | Anti-bloat file index for LLMs | No |

## Quickstart

1. Copy `.env.example` to `/srv/selfhost/.env` (`chmod 600`) on `db-pi.local` and fill in your domain, `VAULT_SUBDIR`, Cloudflare tunnel token, and auth secrets.
2. See [docs/deployment.md](docs/deployment.md) for full `db-pi`, `apps/coach-dash/`, CI/branch-protection, and git workflow instructions.
3. Preview and deploy from your workstation:
   ```bash
   ./deploy.sh --dry-run
   ./deploy.sh
   ```

## Local Testing & CI

```bash
# Python unit & concurrency tests (uses temporary /tmp/*.db files)
.venv/bin/pytest -q

# Syntax checks matching .github/workflows/ci.yml
find services shared -name '*.py' -exec python3 -m py_compile {} +
bash -n deploy.sh scripts/*.sh
node --check apps/coach-dash/server.mjs
```

## Extending the Repo

- **Add a new `db-pi` MCP service:** Create `services/<name>/` (`Dockerfile` with `COPY *.py .`, pinned `requirements.txt`, `server.py` importing `mcp_oauth` and returning `dict` from every FastMCP tool), add the service to `docker-compose.yml` on `mcp-net`, and run `./deploy.sh`.
- **Add a new companion UI/app:** Create `apps/<name>/` (never synced to `db-pi` by `deploy.sh`) and expose it over Tailscale Serve on the companion host, authenticating against `db-pi` with a dedicated read-only or scoped token rather than full read/write credentials.
- **Keep the index current:** Update `llms.txt` whenever files are added, moved, or removed.
