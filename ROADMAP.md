# Roadmap & Rollout Snapshot

Quick resume point for the `home` homelab repository (`db-pi` data host + companion dashboard/agent host).

## Snapshot (Completed Baseline)

- **Public `home` repository:** Parameterized `.env.example`, optional gitignored `.deploy.env`, `docker-compose.yml`, `deploy.sh`, `scripts/`, `README.md`, `docs/deployment.md`, `llms.txt`, and GitHub Actions CI (`.github/workflows/ci.yml`) pushed to a clean single-commit `main` using a GitHub noreply author email.
- **`db-pi` data host (boring, agent-free):** Running Tailscale-only `webdav`, `coach-mcp` (`hlog mcp`, SQLite WAL v4 schema, 11 async tools, read-only `GET /api/snapshot` gated by `COACH_DASH_TOKEN`, per-entry `rolling_7d_avg_weight_lbs`), `vault-mcp`, `cloudflared`, nightly `backup.sh`, and `export-context.sh`.
- **Companion dashboard host:** Running `apps/coach-dash/` (`coach-dash.service` on `127.0.0.1:3001`, Tailscale Serve `/coach`).

## Next Steps (Resume Here)

1. **Branch protection & companion agent PR workflow**
   - Verify the GitHub Ruleset on `main` (require PRs, block force pushes, require `python-and-compose` and `scripts-and-apps` CI status checks).
   - Finalize the scoped bot identity / Fine-Grained PAT on the companion agent host so agents push feature branches and open PRs while human reviews and merges from desktop/mobile.

2. **`db-pi` pull timer ("tick cron")**
   - Add a read-only deploy-key pull timer (`systemd` timer or cron) on `db-pi` that runs `git fetch` / `git pull --ff-only` on `main`.
   - Diff against the last deployed SHA and rebuild/restart `coach-mcp` / `vault-mcp` only when `docker-compose.yml`, `services/`, `shared/`, or `scripts/` changed.
   - Verify `GET /health` returns `ok` and send `ntfy.sh` alerts on deploy or failure while keeping `db-pi` boring and agent-free.

3. **Companion dashboard host pull timer**
   - Add a matching lightweight pull timer on the dashboard host watching `apps/coach-dash/` on `main`.
   - Validate with `node --check`, sync to `~/dev/coach-dash/`, restart `coach-dash.service`, verify `GET /health`, and alert via `ntfy.sh` on failure.

4. **Future expansions & hygiene**
   - Migrate `db-pi` storage to SSD when ready (removes `/tmp` RAM-staging size ceiling for nightly backups).
   - Add future MCP services under `services/<name>/` and companion UIs under `apps/<name>/`, keeping `llms.txt` updated.
   - Keep private live host telemetry and `Homelab/handoff.md` exclusively in Obsidian.
