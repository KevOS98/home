# Roadmap & Rollout Snapshot

Quick resume point for the `home` homelab master architecture source of truth and `db-pi` infrastructure repository (`db-pi`, `gug`, `imac-console`, and client isolation boundaries). This file is the single source of truth for rollout status and next steps.

## Snapshot (Completed Baseline)

- **Public `home` repository & GitHub workflow:** Parameterized `.env.example`, `docker-compose.yml`, `scripts/` (including pull-based `auto-deploy.sh`), `systemd/`, `README.md` (with visible literal same-origin `llms.txt` and bundle URLs), `docs/deployment.md`, `llms.txt` (bare literal same-origin GitHub Pages `raw/` URLs enforced in CI by `tests/test_llms_txt.py`), `tools/build_pages.py` + `.github/workflows/pages.yml` (publishing `llms.txt`, `llms-docs.txt`, `llms-full.txt`, HTML mirrors, `sitemap.xml`, `robots.txt`, and dotfile-safe `raw/*.txt` mirrors), and GitHub Actions CI (`.github/workflows/ci.yml`) on `main` using a GitHub noreply author email. **GitHub branch-protection Ruleset on `main` is live** (PRs required, force pushes blocked, `python-and-compose` and `scripts-and-apps` CI checks required), and a **scoped Fine-Grained PAT / bot identity is configured on `gug`**.
- **`db-pi` data host (boring, agent-free):** Raspberry Pi 4 (4 GB RAM, microSDXC) running Tailscale-only `webdav`, `coach-mcp` (`hlog mcp`, SQLite WAL v4 schema, 11 async tools, read-only `GET /api/snapshot` gated by `COACH_DASH_TOKEN`, per-entry `rolling_7d_avg_weight_lbs`), `vault-mcp` (7 tools), `cloudflared`, pull-based `scripts/auto-deploy.sh` (`selfhost-auto-deploy.timer`), nightly `backup.sh` (`0 3 * * *` cron), and on-deploy/on-demand `export-context.sh`.
- **`gug` (agent, companion & TV host):** Raspberry Pi 4 (8 GB RAM, 64-bit Debian 13 trixie, 128 GB microSDXC), 24/7 bare-metal agent runtime (`pi`, `codex`, Antigravity) isolated by **inbound-only Tailscale Grants** (prevents device hopping). Hosts standalone `coach-dash` (`~/dev/coach-dash/` → `~/.local/share/coach-dash/`, secrets in `~/.config/coach-dash/env`, `coach-dash.service` on `127.0.0.1:3001`, Tailscale Serve `/coach`, `coach-dash-autodeploy.timer`), `voice-bridge` (`127.0.0.1:8787`, Tailscale Serve `/voice`, launching `pi` in `tmux` session `TV` with optional Signal reply delivery), and the living-room LG TV console (`i3` + GPU-accelerated `kitty`, `1920x1080@60` Full RGB HDMI, no DPMS blanking, HDMI-CEC power).
- **`imac-console` (kitchen monitor console):** Repurposed 2010 iMac running minimal Debian (`netinst`) with a mirrored `i3` config matching `gug`; displays `btop` of `gug` (`tmux` session `monitor` over SSH) and serves as a secondary terminal for SSH into `gug` and `db-pi`. SSH access into `gug` and `db-pi` originates only from the personal macOS workstation (M3 Max) and `imac-console`.

## Next Steps (Resume Here)

1. **Future expansions & hygiene**
   - Migrate `db-pi` storage from microSDXC to SSD when ready (removes the ~1.9 GiB `/tmp` RAM-staging ceiling for nightly backups).
   - Add future `db-pi` MCP services under `services/<name>/` (keeping `llms.txt` updated), and create new `gug` apps/orchestrations (e.g., LG webOS TV, home lighting, TTS, proactive vault maintenance, additional backends) as standalone repos under `~/dev/<project>/`.
   - Keep private live host telemetry, secrets, and personal notes outside this public repo (e.g., in Obsidian).
