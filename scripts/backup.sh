#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/local/bin:/usr/bin:/bin:${PATH:-}"

BASE_DIR="${SELFHOST_DIR:-/srv/selfhost}"
ENV_FILE="${BASE_DIR}/.env"

read_env_var() {
  local key="$1"
  if [[ -f "$ENV_FILE" ]]; then
    grep -E "^${key}=" "$ENV_FILE" | head -n1 | cut -d= -f2- | tr -d "\"'\r" || true
  fi
}

if [[ -z "${BACKUP_RETENTION_DAYS:-}" ]]; then
  BACKUP_RETENTION_DAYS="$(read_env_var BACKUP_RETENTION_DAYS)"
fi
if [[ -z "${BACKUP_RCLONE_REMOTE:-}" ]]; then
  BACKUP_RCLONE_REMOTE="$(read_env_var BACKUP_RCLONE_REMOTE)"
fi
if [[ -z "${NTFY_TOPIC:-}" ]]; then
  NTFY_TOPIC="$(read_env_var NTFY_TOPIC)"
fi
if [[ -z "${HEALTHCHECKS_PING_URL:-}" ]]; then
  HEALTHCHECKS_PING_URL="$(read_env_var HEALTHCHECKS_PING_URL)"
fi

RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-30}"
BACKUP_RCLONE_REMOTE="${BACKUP_RCLONE_REMOTE:-remote:pi-backups}"
BACKUP_DEST="${BACKUP_RCLONE_REMOTE%/}/"

STAMP="$(date +%Y%m%d-%H%M%S)"
# /tmp on db-pi is confirmed tmpfs (~1.85 GiB RAM-backed), avoiding microSD wear.
STAGE="/tmp/selfhost-backup-${STAMP}"
ARCHIVE="/tmp/selfhost-${STAMP}.tar.gz"

cleanup() {
  rm -rf "$STAGE" "$ARCHIVE"
}
trap cleanup EXIT

notify_fail() {
  local exit_code=$?
  local line_no=$1
  echo "backup.sh failed (exit ${exit_code}) at line ${line_no}" >&2
  if [[ -n "${NTFY_TOPIC:-}" && "${NTFY_TOPIC}" != "YOUR_TOPIC_HERE" ]]; then
    curl -fsS -m 10 --retry 2 \
      -H "Title: db-pi backup FAILED" \
      -H "Priority: high" \
      -H "Tags: rotating_light" \
      -d "backup.sh exited with code ${exit_code} at line ${line_no}" \
      "https://ntfy.sh/${NTFY_TOPIC}" >/dev/null || true
  else
    echo "Warning: NTFY_TOPIC is not configured in ${ENV_FILE}; skipping alert." >&2
  fi
  if [[ -n "${HEALTHCHECKS_PING_URL:-}" && "${HEALTHCHECKS_PING_URL}" != "YOUR_HEALTHCHECKS_URL_HERE" ]]; then
    curl -fsS -m 10 --retry 2 \
      --data-raw "backup.sh exited with code ${exit_code} at line ${line_no}" \
      "${HEALTHCHECKS_PING_URL%/}/fail" >/dev/null || true
  fi
}
trap 'notify_fail $LINENO' ERR

mkdir -p "$STAGE"

sqlite3 -cmd ".timeout 5000" "${BASE_DIR}/data/coach/coach.db" "PRAGMA optimize;"
sqlite3 -cmd ".timeout 5000" "${BASE_DIR}/data/coach/coach.db" ".backup '${STAGE}/coach.db'"

INTEGRITY="$(sqlite3 "${STAGE}/coach.db" "PRAGMA integrity_check;")"
if [[ "$INTEGRITY" != "ok" ]]; then
  echo "SQLite integrity_check failed: ${INTEGRITY}" >&2
  exit 1
fi

tar -czf "$ARCHIVE" \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.bak' \
  -C "$STAGE" coach.db \
  -C "$BASE_DIR" data/vault docker-compose.yml services shared scripts

rclone copy "$ARCHIVE" "$BACKUP_DEST"
rclone delete "$BACKUP_DEST" --include "selfhost-*.tar.gz" --min-age "${RETENTION_DAYS}d"

if [[ -n "${HEALTHCHECKS_PING_URL:-}" && "${HEALTHCHECKS_PING_URL}" != "YOUR_HEALTHCHECKS_URL_HERE" ]]; then
  curl -fsS -m 10 --retry 3 "${HEALTHCHECKS_PING_URL}" >/dev/null \
    || echo "Warning: Healthchecks.io success ping failed." >&2
fi
