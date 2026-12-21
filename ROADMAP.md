# Roadmap & Rollout Snapshot

Quick resume point for the `home` homelab repository (`db-pi` data host + `gug` companion dashboard/agent host). This file is the single source of truth for rollout status and next steps.

## Snapshot (Completed Baseline)

- **Public `home` repository & GitHub workflow:** Parameterized `.env.example`, optional gitignored `.deploy.env`, `docker-compose.yml`, `deploy.sh`, `scripts/`, `README.md`, `docs/deployment.md`, `llms.txt`, and GitHub Actions CI (`.github/workflows/ci.yml`) on `main` using a GitHub noreply author email. **GitHub branch-protection Ruleset on `main` is live** (PRs required, force pushes blocked, `python-and-compose` and `scripts-and-apps` CI checks required), and a **scoped Fine-Grained PAT / bot identity is configured on `gug`**.
- **`db-pi` data host (boring, agent-free):** Raspberry Pi 4 (4 GB RAM, microSDXC) running Tailscale-only `webdav`, `coach-mcp` (`hlog mcp`, SQLite WAL v4 schema, 11 async tools, read-only `GET /api/snapshot` gated by `COACH_DASH_TOKEN`, per-entry `rolling_7d_avg_weight_lbs`), `vault-mcp` (7 tools), `cloudflared`, nightly `backup.sh` (`0 3 * * *` cron), and on-deploy/on-demand `export-context.sh`.
- **Companion host (`gug`):** Raspberry Pi 4 (8 GB RAM, 64-bit Debian 13 trixie, 24/7 bare-metal agent runtime & homelab orchestration host) running `apps/coach-dash/` (`coach-dash.service` on `127.0.0.1:3001`, Tailscale Serve `/coach`).

## Next Steps (Resume Here)

1. **Sync `db-pi` to latest `main` (human deploy)**
   - Run `./deploy.sh --dry-run` then `./deploy.sh` from a workstation with SSH access to `db-pi.local` to sync parameterized `docker-compose.yml`, `services/vault-mcp/Dockerfile`, and `scripts/` (rebuilds `vault-mcp` and refreshes the non-secret context snapshot).

2. **`db-pi` pull timer ("tick cron") — not yet implemented**
   - Add a read-only deploy-key pull timer (`systemd` timer or cron) on `db-pi` that runs `git fetch` / `git pull --ff-only` on `main`.
   - Diff against the last deployed SHA and rebuild/restart `coach-mcp` / `vault-mcp` only when `docker-compose.yml`, `services/`, `shared/`, or `scripts/` changed.
   - Verify `GET /health` returns `ok` and send `ntfy.sh` alerts on deploy or failure while keeping `db-pi` boring and agent-free.

3. **Companion host (`gug`) pull timer & app layout — not yet implemented**
   - Finalize the `coach-dash` repo/deploy workflow and add a lightweight pull/deploy flow (`node --check`, sync to the runtime directory, restart `coach-dash.service`, verify `GET /health`, and alert via `ntfy.sh` on failure).

4. **Future expansions & hygiene**
   - Migrate `db-pi` storage from microSDXC to SSD when ready (removes the ~1.9 GiB `/tmp` RAM-staging ceiling for nightly backups).
   - Expand `gug` orchestration capabilities (e.g., LG webOS TV, home lighting, TTS, proactive vault maintenance, companion web UIs, additional backends) and add future `db-pi` MCP services under `services/<name>/`, keeping `llms.txt` updated.
   - Keep private live host telemetry, secrets, and personal notes outside this public repo (e.g., in Obsidian).
