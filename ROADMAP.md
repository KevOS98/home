# Roadmap & Rollout Snapshot

Quick resume point for the `home` homelab infrastructure repository (`db-pi` data host + integration boundary with standalone companion apps on `gug`). This file is the single source of truth for rollout status and next steps.

## Snapshot (Completed Baseline)

- **Public `home` repository & GitHub workflow:** Parameterized `.env.example`, `docker-compose.yml`, `scripts/` (including pull-based `auto-deploy.sh`), `systemd/`, `README.md`, `docs/deployment.md`, `llms.txt`, and GitHub Actions CI (`.github/workflows/ci.yml`) on `main` using a GitHub noreply author email. **GitHub branch-protection Ruleset on `main` is live** (PRs required, force pushes blocked, `python-and-compose` and `scripts-and-apps` CI checks required), and a **scoped Fine-Grained PAT / bot identity is configured on `gug`**.
- **`db-pi` data host (boring, agent-free):** Raspberry Pi 4 (4 GB RAM, microSDXC) running Tailscale-only `webdav`, `coach-mcp` (`hlog mcp`, SQLite WAL v4 schema, 11 async tools, read-only `GET /api/snapshot` gated by `COACH_DASH_TOKEN`, per-entry `rolling_7d_avg_weight_lbs`), `vault-mcp` (7 tools), `cloudflared`, pull-based `scripts/auto-deploy.sh` (`selfhost-auto-deploy.timer`), nightly `backup.sh` (`0 3 * * *` cron), and on-deploy/on-demand `export-context.sh`.
- **Companion host (`gug`) & polyrepo split:** Raspberry Pi 4 (8 GB RAM, 64-bit Debian 13 trixie, 24/7 bare-metal agent runtime & homelab orchestration host). `coach-dash` has been extracted into its own standalone repository (`~/dev/coach-dash/` source → `~/.local/share/coach-dash/` runtime, secrets in `~/.config/coach-dash/env`, `coach-dash.service` on `127.0.0.1:3001`, Tailscale Serve `/coach`, optional `coach-dash-autodeploy.timer`).

## Next Steps (Resume Here)

1. **Human CI workflow cleanup (after retiring `deploy.sh`)**
   - Update `.github/workflows/ci.yml` line 43 from `bash -n deploy.sh scripts/*.sh` to `bash -n scripts/*.sh` (requires a human commit since the bot PAT lacks `Workflows` scope; keep job ID `scripts-and-apps` intact).

2. **Future expansions & hygiene**
   - Migrate `db-pi` storage from microSDXC to SSD when ready (removes the ~1.9 GiB `/tmp` RAM-staging ceiling for nightly backups).
   - Add future `db-pi` MCP services under `services/<name>/` (keeping `llms.txt` updated), and create new `gug` apps/orchestrations (e.g., LG webOS TV, home lighting, TTS, proactive vault maintenance, additional backends) as standalone repos under `~/dev/<project>/`.
   - Keep private live host telemetry, secrets, and personal notes outside this public repo (e.g., in Obsidian).
