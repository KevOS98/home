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
| `NTFY_TOPIC` | *(blank — disabled)* | `ntfy.sh` topic for backup and auto-deploy alerts |
| `HEALTHCHECKS_PING_URL` | *(blank — disabled)* | Healthchecks.io ping URL (dead-man's switch + `/fail`) |
| `AUTO_DEPLOY_REPO_DIR` | `/srv/selfhost-repo` | Read-only git checkout polled by `scripts/auto-deploy.sh` |
| `AUTO_DEPLOY_BRANCH` | `main` | Branch tracked by `scripts/auto-deploy.sh` |
| `AUTO_DEPLOY_REMOTE` | `origin` | Git remote polled by `scripts/auto-deploy.sh` |
| `AUTO_DEPLOY_STATE_FILE` | `/srv/selfhost/.auto-deploy-sha` | Last deployed commit SHA (kept outside `AUTO_DEPLOY_REPO_DIR`) |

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

### Pull-Based Auto-Deploy Timer (Recommended)

`scripts/auto-deploy.sh` keeps `db-pi` boring and agent-free using read-only HTTPS against public `KevOS98/home` `main` (no deploy key required):

- Polls via `git ls-remote` every 5 minutes (`systemd/selfhost-auto-deploy.timer.example`, `Persistent=false`). When remote `HEAD`, local `HEAD`, and `/srv/selfhost/.auto-deploy-sha` match, it exits immediately with **zero microSD writes** and zero restarts (no `.git/FETCH_HEAD` write).
- Uses `/tmp` (`tmpfs`) for lock, failed-SHA deduplication, consecutive fetch-failure counter (alerts once on the 3rd failure), and `PYTHONPYCACHEPREFIX`.
- Fast-forwards only on a clean `main` checkout, validates changed Python/Bash/Compose files before syncing, and rsyncs/rebuilds only when `docker-compose.yml`, `services/`, `shared/`, or `scripts/` changed. Always restarts both `coach-mcp` and `vault-mcp` when `shared/` changes (bind-mounted `:ro`).
- Verifies `GET /health` returns `ok` on `coach-mcp` and `vault-mcp`, updates `/srv/selfhost/.auto-deploy-sha`, runs `scripts/export-context.sh`, and sends `ntfy.sh` alerts via `NTFY_TOPIC` on deploy or failure.

**One-time bootstrap on `db-pi.local`:**

```bash
sudo install -d -o "$(id -u)" -g "$(id -g)" /srv/selfhost-repo
git clone --branch main --single-branch https://github.com/KevOS98/home.git /srv/selfhost-repo
/srv/selfhost-repo/scripts/auto-deploy.sh --dry-run
/srv/selfhost-repo/scripts/auto-deploy.sh
sed "s/CHANGE_ME_USER/$(id -un)/g" /srv/selfhost-repo/systemd/selfhost-auto-deploy.service.example \
  | sudo tee /etc/systemd/system/selfhost-auto-deploy.service >/dev/null
sudo cp /srv/selfhost-repo/systemd/selfhost-auto-deploy.timer.example \
  /etc/systemd/system/selfhost-auto-deploy.timer
sudo systemctl daemon-reload
sudo systemctl enable --now selfhost-auto-deploy.timer
systemctl list-timers selfhost-auto-deploy.timer --no-pager
```

*(Once the pull timer is verified live on `db-pi`, open a follow-up PR to retire `deploy.sh` and `.deploy.env` references, plus a human commit updating `bash -n deploy.sh scripts/*.sh` to `bash -n scripts/*.sh` in `.github/workflows/ci.yml` while keeping job ID `scripts-and-apps` intact.)*

### Legacy Workstation Push Runner (`deploy.sh` — Temporary)

`deploy.sh` runs from a **workstation with SSH access to `db-pi.local`** (not from `gug`, which has no SSH access to `db-pi`) and is slated to be retired once `db-pi`'s pull timer is live.

It reads `PI_HOST` and `REMOTE_DIR` from the caller's environment first, then from an optional gitignored `.deploy.env` at repo root, and otherwise defaults to `${USER}@db-pi.local` and `/srv/selfhost`.

```bash
# Optional persistent local override (gitignored):
printf 'PI_HOST=youruser@db-pi.local\nREMOTE_DIR=/srv/selfhost\n' > .deploy.env

# Preview and deploy:
./deploy.sh --dry-run
./deploy.sh
```

`deploy.sh` runs `py_compile` + `bash -n`, rsyncs only `docker-compose.yml`, `services/`, `shared/`, and `scripts/`, rebuilds and restarts `coach-mcp` and `vault-mcp`, verifies `GET /health` returns `ok`, and runs `scripts/export-context.sh` (which stages in `/dev/shm` `tmpfs` and uploads to `${EXPORT_RCLONE_DEST}`).

## 3. Companion Apps on `gug` (Polyrepo Convention)

Companion UIs and standalone projects (starting with `coach-dash`) live in their own repositories outside `home` so agent sessions stay scoped and privacy boundaries stay clean:

- **Source repo:** `~/dev/<app>/` (edit, test, and commit here; private on GitHub when personal/app-specific).
- **Live runtime:** `~/.local/share/<app>/` (updated only by that repo's `deploy.sh` or pull timer; never edited directly).
- **Secrets & config:** `~/.config/<app>/env` (outside git, `chmod 600`).
- **`db-pi` API access:** Authenticate with dedicated read-only or scoped tokens (e.g., `coach-dash` reads `GET /api/snapshot` using `COACH_DASH_TOKEN` rather than `MCP_BEARER_TOKEN`).

## 4. Repository Hygiene, Branch Protection & Forking

### Live GitHub Protections & Agent Identity

- **Branch protection Ruleset on `main` (live):** Requires pull requests before merging, blocks force pushes, and requires `.github/workflows/ci.yml` status checks (`python-and-compose`, `scripts-and-apps`).
- **Scoped agent credentials on `gug` (live):** Uses a Fine-Grained PAT scoped to `KevOS98/home` with **Contents: Read & write** and **Pull requests: Read & write** only (no admin/bypass or `Workflows` scope — `.github/workflows/*.yml` edits require a human commit via GitHub web UI or workstation) so agents open PRs and a human reviews/merges from desktop or mobile.
- **Deploy boundary:** Once `selfhost-auto-deploy.timer` is enabled on `db-pi`, merging a PR to `KevOS98/home:main` auto-deploys within ~5 minutes (no SSH push required). Until then, pull locally and run `./deploy.sh` (see `ROADMAP.md`).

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
