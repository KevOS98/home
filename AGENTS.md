# home Local Repo Rules
- Never assume access to `.env`, `.deploy.env`, `/srv/selfhost/data/`, or SSH to `db-pi.local` (all host connections must include `.local`).
- Never commit personal domains, usernames, emails, vault names, `.env`, or `.deploy.env` to git. Keep private host telemetry, secrets, and personal notes outside this repo (e.g., in Obsidian).
- Every FastMCP tool MUST return a `dict` (never a bare `list`).
- Preserve `build_oauth_config()`, `register_login_route()`, `TransportSecuritySettings(enable_dns_rebinding_protection=False)`, `/health`, and Uvicorn proxy header flags in all MCP servers.
- If splitting `services/<svc>/server.py` into multiple `.py` files, update that service's `Dockerfile` from `COPY server.py .` to `COPY *.py .` (both `coach-mcp` and `vault-mcp` already use `COPY *.py .`).
- Put unit/concurrency tests in `tests/` (excluded from Pi deploy) and run them against temporary `/tmp/*.db` files via `.venv/bin/pytest -q` (see `docs/deployment.md` for one-time `.venv` bootstrap).
- Keep `llms.txt` updated whenever tracked files are added, moved, or removed.
- Persistent context: see `ROADMAP.md` (single source of truth for rollout status & next steps), `docs/homelab-context.md` (architecture, invariants, live baseline; Gemini connector is `hlog mcp`), `docs/deployment.md` (env setup, deploy, polyrepo companion app convention, `.venv` bootstrap, and git/PR runbook), and `docs/coach-skill.md` (active Gemini Coach skill; keep updated in lockstep whenever `coach-mcp` tools or behavior change).

# session footing (companion apps & workflow)
- `coach-mcp` exposes read-only `GET /api/snapshot` gated by dedicated `COACH_DASH_TOKEN` (`503` when unset, isolated from `MCP_BEARER_TOKEN`, zero MCP tool changes); `get_history.metrics_summary.entries` includes per-entry `rolling_7d_avg_weight_lbs`.
- **Polyrepo by default:** Keep `home` focused on core homelab infrastructure and `db-pi` services (public). Put standalone UIs, private apps, and distinct projects (starting with `coach-dash`) in their own repos on `gug`: source in `~/dev/<app>/`, decoupled runtime in `~/.local/share/<app>/` (never edited directly), secrets in `~/.config/<app>/env`. `coach-dash` runs as `systemd --user` `coach-dash.service` on `127.0.0.1:3001`, proxied by Tailscale Serve at `/coach`.
- `deploy.sh` is a temporary workstation push script (not runnable from `gug`, which has no SSH access to `db-pi`) slated for removal once `db-pi`'s pull timer is live.
- Keep `db-pi` boring (no coding agents on `db-pi`). `main` branch protection is live; `.github/workflows/ci.yml` runs `py_compile`, Compose YAML validation, `pytest`, and `bash -n` (job ID `scripts-and-apps` is required by the `main` Ruleset — keep it intact).
