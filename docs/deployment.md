# Deployment, Setup & Git Runbook

## 1. Configuring `/srv/selfhost/.env` on `db-pi.local`

`docker-compose.yml` reads host paths, public URLs, vault subdirectory, and secrets from `/srv/selfhost/.env` (`chmod 600`, never committed).

### Fresh Install

Copy `.env.example` to `/srv/selfhost/.env` on `db-pi.local` (`chmod 600`) and populate all `CHANGE_ME_*` values, `COACH_PUBLIC_BASE_URL`, `VAULT_PUBLIC_BASE_URL`, and `VAULT_SUBDIR`.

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

`deploy.sh` runs `py_compile` + `bash -n`, rsyncs only `docker-compose.yml`, `services/`, `shared/`, and `scripts/`, rebuilds and restarts `coach-mcp` and `vault-mcp`, verifies `GET /health` returns `ok`, and runs `scripts/export-context.sh`.

## 3. Deploying `apps/coach-dash/` (Companion Dashboard Host)

`apps/coach-dash/` stays off `db-pi` and runs on a separate companion host over Tailscale:

1. Copy `apps/coach-dash/` to `~/dev/coach-dash/` on the companion host.
2. Create `~/.config/coach-dash/env` from `apps/coach-dash/env.example` with `COACH_UPSTREAM_URL=https://coach.<your-domain>/api/snapshot` and your read-only `COACH_DASH_TOKEN`.
3. Install `apps/coach-dash/coach-dash.service.example` as `~/.config/systemd/user/coach-dash.service`, then enable and start it:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now coach-dash.service
   tailscale serve --bg --https=443 --set-path=/coach http://127.0.0.1:3001
   ```
4. Remember `server.mjs` caches `public/index.html` in memory at startup — run `systemctl --user restart coach-dash.service` after updating `server.mjs`, `public/index.html`, or `~/.config/coach-dash/env`.

## 4. Publishing a Clean Public Repo & Branch Protection

1. **Verify no personal strings remain** (ensure no temporary local chat logs or private files are present):
   ```bash
   git grep -inE "example-personal-check|gmail|icloud|proton" || true
   ```
2. **Update `llms.txt`:** Replace `<owner>/<repo>` with your GitHub `<user>/<repo>`:
   ```bash
   sed -i '' 's|<owner>/<repo>|your-github-user/db-pi|g' llms.txt
   ```
3. **Use a GitHub noreply email** so personal email addresses are not baked into commits:
   ```bash
   git config user.name "your-github-handle"
   git config user.email "<id>+<user>@users.noreply.github.com"
   ```
4. **Create a clean squashed initial commit** (drops old commit history containing personal commit emails):
   ```bash
   git checkout --orphan clean-main
   git add -A
   git status
   git commit -m "chore: initial public release of db-pi"
   git branch -M clean-main main
   git remote add origin git@github.com:<owner>/<repo>.git
   git push -u origin main
   ```
5. **GitHub repo settings:**
   - Enable branch protection on `main`: require PRs before merging and require `.github/workflows/ci.yml` status checks (`python-and-compose`, `scripts-and-apps`).
   - For a companion coding agent host, issue a fine-grained PAT scoped to this single repo with **Contents: Read & write** and **Pull requests: Read & write** only (no admin/bypass) so agents open PRs and you review/merge from Mac or iPhone.
   - Merging a PR on GitHub does **not** auto-deploy to `db-pi`: pull locally and run `./deploy.sh` (or later configure a read-only deploy-key pull timer on `db-pi` with `ntfy.sh` alerts).

## 5. Git Commit Runbook (After Each Turn)

1. Inspect changes and run checks:
   ```bash
   git status -sb
   git diff --stat
   .venv/bin/pytest -q
   node --check apps/coach-dash/server.mjs
   ```
2. Stage and commit cleanly on a feature branch (or `main` before branch protection is enabled):
   ```bash
   git checkout -b feat/<short-topic>   # when main is branch-protected
   git add -A
   git status
   git commit -m "type(scope): concise summary"
   git push -u origin feat/<short-topic>
   ```
