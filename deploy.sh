#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_ENV_FILE="${REPO_DIR}/.deploy.env"

read_deploy_env() {
  local key="$1"
  if [[ -f "$DEPLOY_ENV_FILE" ]]; then
    grep -E "^${key}=" "$DEPLOY_ENV_FILE" | head -n1 | cut -d= -f2- | tr -d "\"'\r" || true
  fi
}

# Caller environment wins over optional gitignored .deploy.env, which wins over defaults.
if [[ -z "${PI_HOST:-}" ]]; then
  PI_HOST="$(read_deploy_env PI_HOST)"
fi
if [[ -z "${REMOTE_DIR:-}" ]]; then
  REMOTE_DIR="$(read_deploy_env REMOTE_DIR)"
fi

PI_HOST="${PI_HOST:-${USER}@db-pi.local}"
REMOTE_DIR="${REMOTE_DIR:-/srv/selfhost}"

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" || "${1:-}" == "-n" ]]; then
  DRY_RUN=true
fi

cd "$REPO_DIR"

echo "==> Running local syntax checks..."
find services shared -name '*.py' -exec python3 -m py_compile {} +
bash -n deploy.sh
find scripts -name '*.sh' -exec bash -n {} +

RSYNC_OPTS=(
  -rlptzv
  --delete
  --itemize-changes
  --exclude='__pycache__/'
  --exclude='*.pyc'
  --exclude='*.bak'
  --exclude='.DS_Store'
)
if $DRY_RUN; then
  RSYNC_OPTS+=(--dry-run)
  echo "==> DRY RUN: previewing sync to ${PI_HOST}:${REMOTE_DIR}"
else
  echo "==> Syncing code & config to ${PI_HOST}:${REMOTE_DIR}"
fi

rsync "${RSYNC_OPTS[@]}" docker-compose.yml "${PI_HOST}:${REMOTE_DIR}/docker-compose.yml"
for dir in services shared scripts; do
  rsync "${RSYNC_OPTS[@]}" "${dir}/" "${PI_HOST}:${REMOTE_DIR}/${dir}/"
done

if $DRY_RUN; then
  echo "==> Dry run complete. No remote changes made."
  exit 0
fi

echo "==> Rebuilding & restarting MCP containers on ${PI_HOST}..."
ssh "$PI_HOST" bash -s -- "$REMOTE_DIR" <<'EOF'
set -euo pipefail
REMOTE_DIR="$1"
cd "$REMOTE_DIR"
docker compose up -d --build
docker compose restart coach-mcp vault-mcp

for svc in coach-mcp vault-mcp; do
  ok=""
  for _ in 1 2 3 4 5; do
    if ok="$(docker exec "$svc" python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health').read().decode())" 2>/dev/null)" && [[ "$ok" == "ok" ]]; then
      break
    fi
    sleep 1
  done
  if [[ "$ok" != "ok" ]]; then
    echo "Health check failed for $svc" >&2
    docker compose logs --tail=30 "$svc" >&2
    exit 1
  fi
  echo "$svc health: $ok"
done

"${REMOTE_DIR}/scripts/export-context.sh"
EOF

echo "==> Deploy verified and context snapshot refreshed."
