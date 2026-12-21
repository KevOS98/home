# Deployment, Setup & Git Runbook

## 1. Configuring `/srv/selfhost/.env` on `db-pi.local`

`docker-compose.yml` reads host paths, public URLs, vault subdirectory, and secrets from `/srv/selfhost/.env` (`chmod 600`, never committed).

### Fresh Install

Copy `.env.example` to `/srv/selfhost/.env` on `db-pi.local` (`chmod 600`) and populate all `CHANGE_ME_*` values, `COACH_PUBLIC_BASE_URL`, `VAULT_PUBLIC_BASE_URL`, and `VAULT_SUBDIR`.

### Optional Backup & Snapshot Environment Variables

All backup/export overrides are optional; defaults match the standard `db-pi` layout:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SELFHOST_DIR` | `/srv/selfhost` | Base directory on `db-pi` |
| `BACKUP_RETENTION_DAYS` | `30` | Days to retain `selfhost-*.tar.gz` archives |
| `BACKUP_RCLONE_REMOTE` | `remote:pi-backups` | rclone destination directory for nightly backups |
| `EXPORT_RCLONE_DEST` | `remote:pi-backups/db-pi-live-snapshot.md` | rclone file path for `scripts/export-context.sh` |
| `NTFY_TOPIC` | *(blank — disabled)* | `ntfy.sh` topic for failure alerts |
| `HEALTHCHECKS_PING_URL` | *(blank — disabled)* | Healthchecks.io ping URL (dead-man's switch + `/fail`) |

### Upgrading an Existing `db-pi` `.env`

If your existing `/srv/selfhost/.env` already has `PUID`, `PGID`, `TZ`, `WEBDAV_*`, `OAUTH_ADMIN_PASSWORD`, `COACH_MCP_TOKEN`, `VAULT_MCP_TOKEN`, `COACH_DASH_TOKEN`, and `CLOUDFLARE_TUNNEL_TOKEN`, append the three newly parameterized variables on `db-pi.local`:

```bash
ssh <user>@db-pi.local 'cat >> /srv/selfhost/.env << "EOF"

# Added for parameterized docker-compose.yml
COACH_PUBLIC_BASE_URL=https://coach.example.com
VAULT_PUBLIC_BASE_URL=https://vault.example.com
VAULT_SUBDIR=MyVault
EOF'
```

*(Replace `https://coach.example.com`, `https://vault.example.com`, and `MyVault` with your real domain and Obsidian vault directory under `/srv/selfhost/data/vault/`, then verify `docker compose --env-file /srv/selfhost/.env config --quiet` if running compose on `db-pi`.)*

## 2. Deploying to `db-pi.local`

`deploy.sh` reads `PI_HOST` and `REMOTE_DIR` from the caller's environment first, then from an optional gitignored `.deploy.env` at repo root, and otherwise defaults to `${USER}@db-pi.local` and `/srv/selfhost`.

```bash
# Optional persistent local override (gitignored):
printf 'PI_HOST=youruser@db-pi.local\nREMOTE_DIR=/srv/selfhost\n' > .deploy.env

# Preview and deploy:
./deploy.sh --dry-run
./deploy.sh
```

`deploy.sh` runs `py_compile` + `bash -n`, rsyncs only `docker-compose.yml`, `services/`, `shared/`, and `scripts/`, rebuilds and restarts `coach-mcp` and `vault-mcp`, verifies `GET /health` returns `ok`, and runs `scripts/export-context.sh` (which stages in `/dev/shm` `tmpfs` and uploads to `${EXPORT_RCLONE_DEST}`).

## 3. Deploying `apps/coach-dash/` (Companion Host `gug`)

`apps/coach-dash/` stays off `db-pi` and runs on the companion host `gug` over Tailscale:

1. Copy `apps/coach-dash/` to `~/dev/coach-dash/` on `gug`.
2. Create `~/.config/coach-dash/env` from `apps/coach-dash/env.example` with `COACH_UPSTREAM_URL=https://coach.<your-domain>/api/snapshot`, your read-only `COACH_DASH_TOKEN`, and optional `UPSTREAM_TIMEOUT_MS` (default `10000`).
3. Install `apps/coach-dash/coach-dash.service.example` as `~/.config/systemd/user/coach-dash.service`, then enable and start it:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now coach-dash.service
   tailscale serve --bg --https=443 --set-path=/coach http://127.0.0.1:3001
   ```
4. Remember `server.mjs` caches `public/index.html` in memory at startup — run `systemctl --user restart coach-dash.service` after updating `server.mjs`, `public/index.html`, or `~/.config/coach-dash/env`.

## 4. Repository Hygiene, Branch Protection & Forking

### Live GitHub Protections & Agent Identity

- **Branch protection Ruleset on `main` (live):** Requires pull requests before merging, blocks force pushes, and requires `.github/workflows/ci.yml` status checks (`python-and-compose`, `scripts-and-apps`).
- **Scoped agent credentials on `gug` (live):** Uses a Fine-Grained PAT scoped to `KevOS98/home` with **Contents: Read & write** and **Pull requests: Read & write** only (no admin/bypass) so agents open PRs and a human reviews/merges from desktop or mobile.
- **Deploy boundary:** Merging a PR on GitHub does **not** auto-deploy to `db-pi` yet — pull locally and run `./deploy.sh` (see `ROADMAP.md` for planned pull timers).

### Hygiene Checks (Linux & macOS)

1. **Verify no personal strings remain** before opening a PR:
   ```bash
   git grep -inE "example-personal-check|gmail|icloud|proton" || true
   ```
2. **Use a GitHub noreply email** so personal email addresses are not baked into commits:
   ```bash
   git config user.name "your-github-handle"
   git config user.email "<id>+<user>@users.noreply.github.com"
   ```

### Forking / Republishing

If adapting this repo (`https://github.com/KevOS98/home`, `git@github.com:KevOS98/home.git`) under a different GitHub owner/repo:

```bash
python3 -c '
from pathlib import Path
p = Path("llms.txt")
p.write_text(p.read_text().replace("KevOS98/home", "your-github-user/your-repo"))
'
```

## 5. Local Verification & Git Commit Runbook

### One-Time `.venv` Bootstrap (Matches `.github/workflows/ci.yml`)

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r services/coach-mcp/requirements.txt pytest
```

### After Each Turn (Verify, Commit & Open PR)

1. Inspect changes and run the full CI-parity checks:
   ```bash
   git status -sb
   git diff --stat
   find services shared -name '*.py' -exec python3 -m py_compile {} +
   python3 -c "import yaml; yaml.safe_load(open('docker-compose.yml'))"
   .venv/bin/pytest -q
   bash -n deploy.sh scripts/*.sh
   node --check apps/coach-dash/server.mjs
   ```
2. Commit and push on a feature branch (`main` is branch-protected):
   ```bash
   git checkout -b feat/<short-topic>
   git add -A
   git status
   git commit -m "type(scope): concise summary"
   git push -u origin feat/<short-topic>
   gh pr create --base main --head feat/<short-topic>
   ```
