# home Local Repo Rules
- Never assume access to `.env`, `.deploy.env`, `/srv/selfhost/data/`, or SSH to `db-pi.local` (all host connections must include `.local`).
- Never commit personal domains, usernames, emails, vault names, `.env`, or `.deploy.env` to git. Keep private host telemetry, secrets, and personal notes outside this repo (e.g., in Obsidian).
- Every FastMCP tool MUST return a `dict` (never a bare `list`).
- Preserve `build_oauth_config()`, `register_login_route()`, `TransportSecuritySettings(enable_dns_rebinding_protection=False)`, `/health`, and Uvicorn proxy header flags in all MCP servers.
- If splitting `services/<svc>/server.py` into multiple `.py` files, update that service's `Dockerfile` from `COPY server.py .` to `COPY *.py .` (both `coach-mcp` and `vault-mcp` already use `COPY *.py .`).
- Put unit/concurrency tests in `tests/` (excluded from Pi deploy) and run them against temporary `/tmp/*.db` files via `.venv/bin/pytest -q` (see `docs/deployment.md` for one-time `.venv` bootstrap).
- Keep `llms.txt` updated whenever tracked files are added, moved, or removed.
- Persistent context: see `ROADMAP.md` (single source of truth for rollout status & next steps), `docs/homelab-context.md` (architecture, invariants, live baseline; Gemini connector is `hlog mcp`), `docs/deployment.md` (env setup, deploy, `.venv` bootstrap, and git/PR runbook), and `docs/coach-skill.md` (active Gemini Coach skill; keep updated in lockstep whenever `coach-mcp` tools or behavior change).

# session footing (companion dashboard & workflow)
- `coach-mcp` exposes read-only `GET /api/snapshot` gated by dedicated `COACH_DASH_TOKEN` (`503` when unset, isolated from `MCP_BEARER_TOKEN`, zero MCP tool changes); `get_history.metrics_summary.entries` includes per-entry `rolling_7d_avg_weight_lbs`.
- Companion dashboard lives in `apps/coach-dash/` (tracked in this repo, excluded from `db-pi` `deploy.sh`).
- On the companion dashboard/agent host `gug` (Pi 4 8 GB, 64-bit Debian 13 trixie, 24/7 bare-metal agent runtime & homelab orchestration host): app is deployed at `~/dev/coach-dash/`, env file is `~/.config/coach-dash/env` (read-only token, outside git), runs as `systemd --user` service `coach-dash.service` on `127.0.0.1:3001`, proxied by Tailscale Serve at `/coach`.
- `apps/coach-dash/server.mjs` caches `public/index.html` in memory at startup — edits to `server.mjs`, `index.html`, or `~/.config/coach-dash/env` require `systemctl --user restart coach-dash.service`. Keep frontend fetches prefixed with `API_BASE` (`/coach`-aware).
- Keep `db-pi` boring (no coding agents on `db-pi`). `main` branch protection and a scoped Fine-Grained PAT are live; `.github/workflows/ci.yml` runs `py_compile`, Compose YAML validation, `pytest`, `bash -n`, and `node --check` (pull timers pending — see `ROADMAP.md`).
