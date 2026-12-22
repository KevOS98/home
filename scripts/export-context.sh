#!/usr/bin/env bash
set -euo pipefail
umask 077
shopt -s nullglob

BASE_DIR="${SELFHOST_DIR:-/srv/selfhost}"
ENV_FILE="${BASE_DIR}/.env"

read_env_var() {
  local key="$1"
  if [[ -f "$ENV_FILE" ]]; then
    grep -E "^${key}=" "$ENV_FILE" | head -n1 | cut -d= -f2- | tr -d "\"'\r" || true
  fi
}

if [[ -z "${EXPORT_RCLONE_DEST:-}" ]]; then
  EXPORT_RCLONE_DEST="$(read_env_var EXPORT_RCLONE_DEST)"
fi
if [[ -z "${TZ:-}" ]]; then
  TZ="$(read_env_var TZ)"
fi

REMOTE_DEST="${EXPORT_RCLONE_DEST:-remote:pi-backups/db-pi-live-snapshot.md}"
SNAPSHOT_TZ="${TZ:-America/Los_Angeles}"
TMP_FILE="$(mktemp /dev/shm/db-pi-live-snapshot.XXXXXX.md)"
trap 'rm -f "$TMP_FILE"' EXIT

dump_file() {
  local title="$1"
  local path="$2"
  local lang="${3:-}"
  if [[ -f "$path" ]]; then
    printf '\n## %s\n\n````%s\n' "$title" "$lang" >> "$TMP_FILE"
    cat "$path" >> "$TMP_FILE"
    printf '\n````\n' >> "$TMP_FILE"
  fi
}

{
  printf '# db-pi Live Context Snapshot\n\n'
  printf -- '- **Generated:** %s\n' "$(TZ="$SNAPSHOT_TZ" date "+%Y-%m-%d %H:%M %Z")"
  printf -- '- **Host:** %s (%s)\n' "$(hostname)" "$(uname -m)"
  if [[ -f "$BASE_DIR/.auto-deploy-sha" ]]; then
    printf -- '- **Deployed Commit:** %s\n' "$(head -n1 "$BASE_DIR/.auto-deploy-sha" | tr -d '[:space:]')"
  fi
  printf -- '- **Scope:** Non-secret configs, service code, scripts, and SQLite schema only.\n'

  printf '\n## Running Containers (`docker compose ps`)\n\n````text\n'
  docker compose -f "$BASE_DIR/docker-compose.yml" ps 2>&1 || true
  printf '````\n'

  printf '\n## Directory Structure (`%s`, excluding vault/oauth contents)\n\n````text\n' "$BASE_DIR"
  find "$BASE_DIR" -maxdepth 3 \
    -not -path "$BASE_DIR/data/vault/*" \
    -not -path "$BASE_DIR/data/oauth/*" \
    | sort
  printf '````\n'

  if [[ -f "$BASE_DIR/.env" ]]; then
    printf '\n## `.env` Keys Present (Values Stripped)\n\n````text\n'
    grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$BASE_DIR/.env" | cut -d= -f1 | sort || true
    printf '````\n'
  fi

  if [[ -f "$BASE_DIR/data/coach/coach.db" ]]; then
    printf '\n## `coach.db` SQLite Schema\n\n````sql\n'
    sqlite3 -cmd ".timeout 5000" "$BASE_DIR/data/coach/coach.db" ".schema" || true
    printf '````\n'
  fi

  printf '\n## User Crontab (`crontab -l`)\n\n````text\n'
  crontab -l 2>/dev/null || echo "(no crontab)"
  printf '````\n'
} > "$TMP_FILE"

dump_file "docker-compose.yml" "$BASE_DIR/docker-compose.yml" "yaml"
for py_file in "$BASE_DIR"/shared/*.py; do
  dump_file "shared/$(basename "$py_file")" "$py_file" "python"
done

for svc_dir in "$BASE_DIR"/services/*; do
  [[ -d "$svc_dir" ]] || continue
  svc_name="$(basename "$svc_dir")"
  dump_file "services/$svc_name/Dockerfile" "$svc_dir/Dockerfile" "dockerfile"
  dump_file "services/$svc_name/requirements.txt" "$svc_dir/requirements.txt" "text"
  for py_file in "$svc_dir"/*.py; do
    dump_file "services/$svc_name/$(basename "$py_file")" "$py_file" "python"
  done
done

for sh_file in "$BASE_DIR"/scripts/*.sh; do
  dump_file "scripts/$(basename "$sh_file")" "$sh_file" "bash"
done

rclone copyto "$TMP_FILE" "$REMOTE_DEST"
echo "Exported $(wc -c < "$TMP_FILE") bytes -> $REMOTE_DEST"
