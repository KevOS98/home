# Roadmap & Rollout Snapshot

Quick resume point for the `home` homelab infrastructure repository (`db-pi` data host + integration boundary with standalone companion apps on `gug`). This file is the single source of truth for rollout status and next steps.

## Snapshot (Completed Baseline)

- **Public `home` repository & GitHub workflow:** Parameterized `.env.example`, optional gitignored `.deploy.env`, `docker-compose.yml`, temporary workstation `deploy.sh`, `scripts/`, `README.md`, `docs/deployment.md`, `llms.txt`, and GitHub Actions CI (`.github/workflows/ci.yml`) on `main` using a GitHub noreply author email. **GitHub branch-protection Ruleset on `main` is live** (PRs required, force pushes blocked, `python-and-compose` and `scripts-and-apps` CI checks required), and a **scoped Fine-Grained PAT / bot identity is configured on `gug`**.
- **`db-pi` data host (boring, agent-free):** Raspberry Pi 4 (4 GB RAM, microSDXC) running Tailscale-only `webdav`, `coach-mcp` (`hlog mcp`, SQLite WAL v4 schema, 11 async tools, read-only `GET /api/snapshot` gated by `COACH_DASH_TOKEN`, per-entry `rolling_7d_avg_weight_lbs`), `vault-mcp` (7 tools), `cloudflared`, nightly `backup.sh` (`0 3 * * *` cron), and on-deploy/on-demand `export-context.sh`.
- **Companion host (`gug`) & polyrepo split:** Raspberry Pi 4 (8 GB RAM, 64-bit Debian 13 trixie, 24/7 bare-metal agent runtime & homelab orchestration host). `coach-dash` has been extracted into its own standalone repository (`~/dev/coach-dash/` source → `~/.local/share/coach-dash/` runtime, secrets in `~/.config/coach-dash/env`, `coach-dash.service` on `127.0.0.1:3001`, Tailscale Serve `/coach`).

## Next Steps (Resume Here)

1. **Bootstrap the `db-pi` pull timer (also syncs the 4 files behind `main`)**
   - `scripts/auto-deploy.sh` and `systemd/selfhost-auto-deploy.{service,timer}.example` are implemented for read-only HTTPS polling of `KevOS98/home` `main` (zero microSD writes on no-op ticks, selective sync/rebuild, mandatory `shared/` restart, `/health`, `export-context.sh`, `ntfy.sh` alerts).
   - Once this PR is merged, run the 1-time bootstrap commands from `docs/deployment.md` on `db-pi.local` to clone `/srv/selfhost-repo`, run the initial deploy (brings `docker-compose.yml`, `services/vault-mcp/Dockerfile`, `scripts/backup.sh`, and `scripts/export-context.sh` current), and enable `selfhost-auto-deploy.timer`.

2. **Retire `deploy.sh` and `.deploy.env` (follow-up PR)**
   - Once `selfhost-auto-deploy.timer` is verified live on `db-pi`, remove `deploy.sh` and `.deploy.env` references (plus a human commit updating `.github/workflows/ci.yml` from `bash -n deploy.sh scripts/*.sh` to `bash -n scripts/*.sh`, keeping job ID `scripts-and-apps` intact).

3. **`coach-dash` optional pull timer (managed in `~/dev/coach-dash/`)**
   - `auto-deploy.sh` and `systemd --user` timer examples live in `~/dev/coach-dash/` (`Pi-9877/coach-dash`); enable them on `gug` if automatic pulls on clean `main` are desired.

4. **Future expansions & hygiene**
   - Migrate `db-pi` storage from microSDXC to SSD when ready (removes the ~1.9 GiB `/tmp` RAM-staging ceiling for nightly backups).
   - Add future `db-pi` MCP services under `services/<name>/` (keeping `llms.txt` updated), and create new `gug` apps/orchestrations (e.g., LG webOS TV, home lighting, TTS, proactive vault maintenance, additional backends) as standalone repos under `~/dev/<project>/`.
   - Keep private live host telemetry, secrets, and personal notes outside this public repo (e.g., in Obsidian).
