#!/usr/bin/env bash
set -Eeuo pipefail

# Read an env value from ENV_FILE without sourcing it.
read_env_var() {
  local env_file="$1"
  local key="$2"
  if [[ -f "$env_file" ]]; then
    grep -E "^${key}=" "$env_file" | head -n1 | cut -d= -f2- | tr -d "\"'\r" || true
  fi
}

usage() {
  cat <<'EOF'
Usage: auto-deploy.sh [--dry-run|-n] [--force|-f] [--help|-h]

Pull-based auto-deploy for db-pi:
  - Uses read-only HTTPS git ls-remote / fetch / pull --ff-only against main.
  - Exits with zero microSD writes when remote HEAD matches local HEAD and
    the last deployed SHA.
  - Selectively validates, rsyncs, rebuilds/restarts only changed runtime paths
    (always restarts both coach-mcp and vault-mcp when shared/ changes).
  - Verifies GET /health == ok on coach-mcp and vault-mcp, runs
    scripts/export-context.sh, and sends ntfy.sh alerts on deploy or failure.
EOF
}

# Trap-referenced state (top-level so EXIT/ERR traps can read them after main returns).
CURRENT_STEP="init"
DEPLOY_TARGET_SHA=""
ALERT_SENT=false
DRY_RUN=false
NTFY_TOPIC=""
FAILED_SHA_FILE=""
PYCACHE_DIR=""
LAST_ERR_LINE=""

send_ntfy() {
  local title="$1"
  local priority="$2"
  local tags="$3"
  local body="$4"
  if [[ -n "${NTFY_TOPIC:-}" ]]; then
    curl -fsS -m 10 --retry 2 \
      -H "Title: ${title}" \
      -H "Priority: ${priority}" \
      -H "Tags: ${tags}" \
      -d "$body" \
      "https://ntfy.sh/${NTFY_TOPIC}" >/dev/null || true
  fi
}

on_err() {
  LAST_ERR_LINE="$1"
}

cleanup() {
  local exit_code=$?
  if [[ -n "$PYCACHE_DIR" ]]; then
    rm -rf "$PYCACHE_DIR"
  fi
  if [[ "$exit_code" -ne 0 ]] && ! $ALERT_SENT; then
    ALERT_SENT=true
    if [[ -n "$DEPLOY_TARGET_SHA" && -n "$FAILED_SHA_FILE" ]] && ! $DRY_RUN; then
      printf '%s\n' "$DEPLOY_TARGET_SHA" > "${FAILED_SHA_FILE}.tmp"
      mv "${FAILED_SHA_FILE}.tmp" "$FAILED_SHA_FILE"
    fi
    local sha_note=""
    if [[ -n "$DEPLOY_TARGET_SHA" ]]; then
      sha_note=" (commit ${DEPLOY_TARGET_SHA:0:7})"
    fi
    local line_note=""
    if [[ -n "$LAST_ERR_LINE" ]]; then
      line_note=", line ${LAST_ERR_LINE}"
    fi
    echo "auto-deploy.sh failed during '${CURRENT_STEP}'${sha_note} (exit ${exit_code}${line_note})" >&2
    if ! $DRY_RUN; then
      send_ntfy \
        "db-pi auto-deploy FAILED" \
        "high" \
        "rotating_light" \
        "Failed during '${CURRENT_STEP}'${sha_note} (exit ${exit_code}${line_note})"
    fi
  fi
}

main() {
  export PATH="/usr/local/bin:/usr/bin:/bin:${PATH:-}"

  DRY_RUN=false
  local FORCE=false

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run|-n)
        DRY_RUN=true
        ;;
      --force|-f)
        FORCE=true
        ;;
      --help|-h)
        usage
        exit 0
        ;;
      *)
        echo "Unknown option: $1" >&2
        usage >&2
        exit 2
        ;;
    esac
    shift
  done

  local BASE_DIR="${SELFHOST_DIR:-/srv/selfhost}"
  local ENV_FILE="${BASE_DIR}/.env"

  local REPO_DIR="${AUTO_DEPLOY_REPO_DIR:-$(read_env_var "$ENV_FILE" AUTO_DEPLOY_REPO_DIR)}"
  REPO_DIR="${REPO_DIR:-${BASE_DIR}-repo}"

  local BRANCH="${AUTO_DEPLOY_BRANCH:-$(read_env_var "$ENV_FILE" AUTO_DEPLOY_BRANCH)}"
  BRANCH="${BRANCH:-main}"

  local REMOTE="${AUTO_DEPLOY_REMOTE:-$(read_env_var "$ENV_FILE" AUTO_DEPLOY_REMOTE)}"
  REMOTE="${REMOTE:-origin}"

  local STATE_FILE="${AUTO_DEPLOY_STATE_FILE:-$(read_env_var "$ENV_FILE" AUTO_DEPLOY_STATE_FILE)}"
  STATE_FILE="${STATE_FILE:-${BASE_DIR}/.auto-deploy-sha}"

  NTFY_TOPIC="${NTFY_TOPIC:-$(read_env_var "$ENV_FILE" NTFY_TOPIC)}"

  # RAM-backed (tmpfs) runtime state to avoid microSD writes on no-op ticks.
  local LOCK_FILE="${AUTO_DEPLOY_LOCK_FILE:-/tmp/selfhost-auto-deploy.lock}"
  FAILED_SHA_FILE="${AUTO_DEPLOY_FAILED_SHA_FILE:-/tmp/selfhost-auto-deploy-failed-sha}"
  local FETCH_FAIL_COUNT_FILE="${AUTO_DEPLOY_FETCH_FAIL_COUNT_FILE:-/tmp/selfhost-auto-deploy-fetch-failures}"
  PYCACHE_DIR="/tmp/selfhost-auto-deploy-pycache-$$"

  CURRENT_STEP="init"
  DEPLOY_TARGET_SHA=""
  ALERT_SENT=false
  LAST_ERR_LINE=""

  trap 'on_err $LINENO' ERR
  trap cleanup EXIT

  # Non-blocking lock in /tmp so overlapping timer ticks exit cleanly.
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    exit 0
  fi

  CURRENT_STEP="check repo"
  if [[ ! -d "${REPO_DIR}/.git" ]]; then
    echo "Repository not found at ${REPO_DIR} (missing .git directory)." >&2
    exit 1
  fi

  local LOCAL_HEAD
  LOCAL_HEAD="$(git -C "$REPO_DIR" rev-parse HEAD)"

  local LAST_DEPLOYED_SHA=""
  if [[ -f "$STATE_FILE" ]]; then
    LAST_DEPLOYED_SHA="$(head -n1 "$STATE_FILE" | tr -d '[:space:]')"
  fi

  # Zero-write read-only remote check (does NOT write .git/FETCH_HEAD).
  CURRENT_STEP="git ls-remote"
  local ls_remote_out=""
  if ! ls_remote_out="$(GIT_TERMINAL_PROMPT=0 git -C "$REPO_DIR" \
    -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=15 \
    ls-remote --exit-code "$REMOTE" "refs/heads/${BRANCH}" 2>&1)"; then
    local fail_count=0
    if [[ -f "$FETCH_FAIL_COUNT_FILE" ]]; then
      fail_count="$(tr -d '[:space:]' < "$FETCH_FAIL_COUNT_FILE" || true)"
    fi
    if [[ ! "$fail_count" =~ ^[0-9]+$ ]]; then
      fail_count=0
    fi
    fail_count=$((fail_count + 1))
    printf '%s\n' "$fail_count" > "$FETCH_FAIL_COUNT_FILE"
    echo "git ls-remote failed (${fail_count} consecutive): ${ls_remote_out}" >&2
    ALERT_SENT=true
    if [[ "$fail_count" -eq 3 ]] && ! $DRY_RUN; then
      send_ntfy \
        "db-pi auto-deploy fetch FAILED" \
        "high" \
        "warning" \
        "git ls-remote failed ${fail_count} consecutive times for ${REMOTE}/${BRANCH}"
    fi
    exit 1
  fi
  rm -f "$FETCH_FAIL_COUNT_FILE"

  local REMOTE_SHA
  REMOTE_SHA="$(awk 'NR==1 {print $1}' <<< "$ls_remote_out")"
  if [[ ! "$REMOTE_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Unexpected SHA from git ls-remote: '${REMOTE_SHA}'" >&2
    exit 1
  fi

  # True no-op fast exit (zero microSD writes).
  if ! $FORCE && [[ -n "$LAST_DEPLOYED_SHA" && "$REMOTE_SHA" == "$LOCAL_HEAD" && "$REMOTE_SHA" == "$LAST_DEPLOYED_SHA" ]]; then
    exit 0
  fi

  # Skip previously failed SHA to avoid repeated retries / alert spam until a fix is pushed.
  if ! $FORCE && [[ -f "$FAILED_SHA_FILE" ]]; then
    local last_failed=""
    last_failed="$(tr -d '[:space:]' < "$FAILED_SHA_FILE")"
    if [[ "$last_failed" == "$REMOTE_SHA" ]]; then
      echo "Skipping previously failed commit ${REMOTE_SHA:0:7}; push a fix or re-run with --force." >&2
      exit 0
    fi
  fi

  # Ensure repo is on the expected branch and clean before pulling.
  CURRENT_STEP="check branch and clean tree"
  local CURRENT_BRANCH
  CURRENT_BRANCH="$(git -C "$REPO_DIR" symbolic-ref --short HEAD 2>/dev/null || true)"
  if [[ "$CURRENT_BRANCH" != "$BRANCH" ]]; then
    echo "Repository is on branch '${CURRENT_BRANCH:-detached}', expected '${BRANCH}'." >&2
    exit 1
  fi

  if ! git -C "$REPO_DIR" diff --quiet \
    || ! git -C "$REPO_DIR" diff --cached --quiet \
    || [[ -n "$(git -C "$REPO_DIR" ls-files --others --exclude-standard)" ]]; then
    echo "Repository working tree at ${REPO_DIR} is dirty; refusing to pull." >&2
    exit 1
  fi

  if $DRY_RUN && [[ "$LOCAL_HEAD" != "$REMOTE_SHA" ]]; then
    echo "DRY RUN: would fetch and fast-forward ${LOCAL_HEAD:0:7} -> ${REMOTE_SHA:0:7} in ${REPO_DIR} and evaluate deploy."
    exit 0
  fi

  DEPLOY_TARGET_SHA="$REMOTE_SHA"

  if [[ "$LOCAL_HEAD" != "$REMOTE_SHA" ]]; then
    CURRENT_STEP="git pull"
    GIT_TERMINAL_PROMPT=0 git -C "$REPO_DIR" \
      -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=15 \
      fetch --quiet "$REMOTE" "$BRANCH"
    GIT_TERMINAL_PROMPT=0 git -C "$REPO_DIR" \
      pull --ff-only --quiet "$REMOTE" "$BRANCH"
  fi

  local TARGET_SHA
  TARGET_SHA="$(git -C "$REPO_DIR" rev-parse HEAD)"
  DEPLOY_TARGET_SHA="$TARGET_SHA"

  local COMPOSE_CHANGED=false
  local COACH_CHANGED=false
  local VAULT_CHANGED=false
  local OTHER_SERVICE_CHANGED=false
  local SHARED_CHANGED=false
  local SCRIPTS_CHANGED=false
  local FULL_DEPLOY=false

  if $FORCE \
    || [[ -z "$LAST_DEPLOYED_SHA" ]] \
    || ! git -C "$REPO_DIR" cat-file -e "${LAST_DEPLOYED_SHA}^{commit}" 2>/dev/null; then
    FULL_DEPLOY=true
    COMPOSE_CHANGED=true
    COACH_CHANGED=true
    VAULT_CHANGED=true
    SHARED_CHANGED=true
    SCRIPTS_CHANGED=true
  else
    local changed_files
    changed_files="$(git -C "$REPO_DIR" diff --name-only "${LAST_DEPLOYED_SHA}..${TARGET_SHA}")"
    while IFS= read -r path; do
      [[ -n "$path" ]] || continue
      case "$path" in
        docker-compose.yml)
          COMPOSE_CHANGED=true
          ;;
        services/coach-mcp/*)
          COACH_CHANGED=true
          ;;
        services/vault-mcp/*)
          VAULT_CHANGED=true
          ;;
        services/*)
          OTHER_SERVICE_CHANGED=true
          ;;
        shared/*)
          SHARED_CHANGED=true
          ;;
        scripts/*)
          SCRIPTS_CHANGED=true
          ;;
      esac
    done <<< "$changed_files"
  fi

  if ! $COMPOSE_CHANGED \
    && ! $COACH_CHANGED \
    && ! $VAULT_CHANGED \
    && ! $OTHER_SERVICE_CHANGED \
    && ! $SHARED_CHANGED \
    && ! $SCRIPTS_CHANGED; then
    if $DRY_RUN; then
      echo "DRY RUN: no runtime paths changed (${LAST_DEPLOYED_SHA:0:7}..${TARGET_SHA:0:7})."
      exit 0
    fi
    CURRENT_STEP="write state"
    printf '%s\n' "$TARGET_SHA" > "${STATE_FILE}.tmp"
    mv "${STATE_FILE}.tmp" "$STATE_FILE"
    rm -f "$FAILED_SHA_FILE"
    echo "No runtime paths changed (${LAST_DEPLOYED_SHA:0:7}..${TARGET_SHA:0:7}); recorded ${TARGET_SHA:0:7}."
    exit 0
  fi

  # Pre-sync validation in REPO_DIR (pycache redirected to /tmp tmpfs).
  CURRENT_STEP="syntax validation"
  if $COACH_CHANGED || $VAULT_CHANGED || $OTHER_SERVICE_CHANGED || $SHARED_CHANGED; then
    PYTHONPYCACHEPREFIX="$PYCACHE_DIR" find "${REPO_DIR}/services" "${REPO_DIR}/shared" -name '*.py' -exec python3 -m py_compile {} +
  fi
  if $SCRIPTS_CHANGED; then
    find "${REPO_DIR}/scripts" -name '*.sh' -exec bash -n {} +
  fi
  if $COMPOSE_CHANGED; then
    docker compose --env-file "$ENV_FILE" -f "${REPO_DIR}/docker-compose.yml" config --quiet
  fi

  if $DRY_RUN; then
    echo "DRY RUN: target commit ${TARGET_SHA:0:7} (full_deploy=${FULL_DEPLOY})"
    echo "  compose=${COMPOSE_CHANGED} coach=${COACH_CHANGED} vault=${VAULT_CHANGED} other_svc=${OTHER_SERVICE_CHANGED} shared=${SHARED_CHANGED} scripts=${SCRIPTS_CHANGED}"
    if $FULL_DEPLOY || $COMPOSE_CHANGED || $OTHER_SERVICE_CHANGED; then
      echo "  docker: compose up -d --build"
    elif $COACH_CHANGED || $VAULT_CHANGED; then
      echo "  docker: compose up -d --build (changed services only)"
    else
      echo "  docker: no build needed"
    fi
    if $FULL_DEPLOY || $SHARED_CHANGED; then
      echo "  docker: compose restart coach-mcp vault-mcp"
    fi
    echo "  verify: GET /health on coach-mcp and vault-mcp"
    echo "  export: ${BASE_DIR}/scripts/export-context.sh"
    exit 0
  fi

  # Selective local rsync from REPO_DIR -> BASE_DIR.
  CURRENT_STEP="rsync"
  local RSYNC_OPTS=(
    -rlpt
    --delete
    --itemize-changes
    --exclude='__pycache__/'
    --exclude='*.pyc'
    --exclude='*.bak'
    --exclude='.DS_Store'
  )
  local ACTIONS=()

  if $COMPOSE_CHANGED; then
    rsync "${RSYNC_OPTS[@]}" "${REPO_DIR}/docker-compose.yml" "${BASE_DIR}/docker-compose.yml"
    ACTIONS+=("synced docker-compose.yml")
  fi
  if $COACH_CHANGED || $VAULT_CHANGED || $OTHER_SERVICE_CHANGED; then
    rsync "${RSYNC_OPTS[@]}" "${REPO_DIR}/services/" "${BASE_DIR}/services/"
    ACTIONS+=("synced services/")
  fi
  if $SHARED_CHANGED; then
    rsync "${RSYNC_OPTS[@]}" "${REPO_DIR}/shared/" "${BASE_DIR}/shared/"
    ACTIONS+=("synced shared/")
  fi
  if $SCRIPTS_CHANGED; then
    rsync "${RSYNC_OPTS[@]}" "${REPO_DIR}/scripts/" "${BASE_DIR}/scripts/"
    ACTIONS+=("synced scripts/")
  fi

  # Selective Docker Compose rebuild & restart.
  local COMPOSE_CMD=(docker compose --env-file "$ENV_FILE" -f "${BASE_DIR}/docker-compose.yml")
  if $FULL_DEPLOY || $COMPOSE_CHANGED || $OTHER_SERVICE_CHANGED; then
    CURRENT_STEP="docker compose up --build"
    "${COMPOSE_CMD[@]}" up -d --build
    ACTIONS+=("compose up --build")
  elif $COACH_CHANGED || $VAULT_CHANGED; then
    local BUILD_SERVICES=()
    if $COACH_CHANGED; then
      BUILD_SERVICES+=(coach-mcp)
    fi
    if $VAULT_CHANGED; then
      BUILD_SERVICES+=(vault-mcp)
    fi
    CURRENT_STEP="docker compose up --build ${BUILD_SERVICES[*]}"
    "${COMPOSE_CMD[@]}" up -d --build "${BUILD_SERVICES[@]}"
    ACTIONS+=("rebuilt ${BUILD_SERVICES[*]}")
  fi

  # shared/ is bind-mounted :ro into both MCP containers, so always restart both.
  if $FULL_DEPLOY || $SHARED_CHANGED; then
    CURRENT_STEP="docker compose restart coach-mcp vault-mcp"
    "${COMPOSE_CMD[@]}" restart coach-mcp vault-mcp
    ACTIONS+=("restarted coach-mcp vault-mcp")
  fi

  # Verify GET /health returns ok on both MCP containers.
  CURRENT_STEP="health check"
  local svc ok attempt
  for svc in coach-mcp vault-mcp; do
    ok=""
    for attempt in $(seq 1 15); do
      if ok="$(docker exec "$svc" python -c "import urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); assert r.status == 200; print(r.read().decode().strip())" 2>/dev/null)" && [[ "$ok" == "ok" ]]; then
        break
      fi
      sleep 2
    done
    if [[ "$ok" != "ok" ]]; then
      CURRENT_STEP="health check (${svc})"
      echo "Health check failed for ${svc}" >&2
      "${COMPOSE_CMD[@]}" logs --tail=30 "$svc" >&2 || true
      exit 1
    fi
    echo "${svc} health: ${ok}"
  done

  # Persist deployed SHA before export-context.sh so state matches live containers.
  CURRENT_STEP="write state"
  printf '%s\n' "$TARGET_SHA" > "${STATE_FILE}.tmp"
  mv "${STATE_FILE}.tmp" "$STATE_FILE"
  rm -f "$FAILED_SHA_FILE"

  local COMMIT_SUMMARY
  COMMIT_SUMMARY="$(git -C "$REPO_DIR" log -1 --format='%h %s' "$TARGET_SHA")"
  local ACTION_TEXT=""
  printf -v ACTION_TEXT '%s, ' "${ACTIONS[@]}"
  ACTION_TEXT="${ACTION_TEXT%, }"

  CURRENT_STEP="export-context"
  if "${BASE_DIR}/scripts/export-context.sh"; then
    echo "Deployed ${TARGET_SHA:0:7}: ${ACTION_TEXT}"
    send_ntfy \
      "db-pi deployed ${TARGET_SHA:0:7}" \
      "default" \
      "white_check_mark" \
      "${COMMIT_SUMMARY} (${ACTION_TEXT}; health ok; context exported)"
  else
    ALERT_SENT=true
    echo "Deployed ${TARGET_SHA:0:7}, but scripts/export-context.sh failed." >&2
    send_ntfy \
      "db-pi deployed ${TARGET_SHA:0:7} (snapshot export failed)" \
      "high" \
      "warning" \
      "${COMMIT_SUMMARY} (${ACTION_TEXT}; health ok; export-context.sh failed)"
    exit 1
  fi
}

main "$@"
