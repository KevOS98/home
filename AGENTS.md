# home Local Repo Rules
- Never assume access to `.env`, `.deploy.env`, `/srv/selfhost/data/`, or SSH to `db-pi.local` (all host connections must include `.local`).
- Never commit personal domains, usernames, emails, vault names, `.env`, or `.deploy.env` to git. Keep private host telemetry and `Homelab/handoff.md` in Obsidian.
- Every FastMCP tool MUST return a `dict` (never a bare `list`).
- Preserve `build_oauth_config()`, `register_login_route()`, `TransportSecuritySettings(enable_dns_rebinding_protection=False)`, `/health`, and Uvicorn proxy header flags in all MCP servers.
- If splitting `services/<svc>/server.py` into multiple `.py` files, update that service's `Dockerfile` from `COPY server.py .` to `COPY *.py .` (both `coach-mcp` and `vault-mcp` already use `COPY *.py .`).
- Put unit/concurrency tests in `tests/` (excluded from Pi deploy) and run them against temporary `/tmp/*.db` files via `.venv/bin/pytest`.
- Keep `llms.txt` updated whenever tracked files are added, moved, or removed.
- Persistent context: see `ROADMAP.md` (rollout snapshot & next steps), `docs/homelab-context.md` (architecture, invariants, roadmap; Gemini connector is `hlog mcp`), `docs/deployment.md` (env setup, deploy, and git runbook), and `docs/coach-skill.md` (active Gemini Coach skill; keep updated in lockstep whenever `coach-mcp` tools or behavior change).

# user request
- Please mention git commands for committing properly after turns in a runbook thanks!

# session footing (companion dashboard & workflow)
- `coach-mcp` exposes read-only `GET /api/snapshot` gated by dedicated `COACH_DASH_TOKEN` (`503` when unset, isolated from `MCP_BEARER_TOKEN`, zero MCP tool changes); `get_history.metrics_summary.entries` includes per-entry `rolling_7d_avg_weight_lbs`.
- Companion dashboard lives in `apps/coach-dash/` (tracked locally, excluded from `deploy.sh`).
- On the companion dashboard host: app is deployed at `~/dev/coach-dash/`, env file is `~/.config/coach-dash/env` (read-only token, outside git), runs as `systemd --user` service `coach-dash.service` on `127.0.0.1:3001`, proxied by Tailscale Serve at `/coach`.
- `apps/coach-dash/server.mjs` caches `public/index.html` in memory at startup — edits to `server.mjs`, `index.html`, or `~/.config/coach-dash/env` require `systemctl --user restart coach-dash.service`. Keep frontend fetches prefixed with `API_BASE` (`/coach`-aware).
- Keep `db-pi` boring (no coding agents on `db-pi`). PR workflow uses branch-protected `main` + `.github/workflows/ci.yml` (`pytest` + `node --check`), with optional pull-based auto-deploy later.
