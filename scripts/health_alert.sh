#!/usr/bin/env bash
set -euo pipefail
if [ -n "${LC_ALL:-}" ] && [ -z "${LC_CTYPE:-}" ] && [ -z "${LANG:-}" ]; then
  export LC_CTYPE="$LC_ALL"
fi
unset LC_ALL
export LC_NUMERIC=C LC_COLLATE=C

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="${SERVICE_NAME:-grouchibot}"
DISK_THRESHOLD=80
MEM_THRESHOLD=85
SWAP_THRESHOLD=50
COOLDOWN_SECONDS=21600
DEFAULT_STATE_DIR="${XDG_STATE_HOME:-}"
if [ -z "$DEFAULT_STATE_DIR" ]; then
  USER_HOME="${HOME:-}"
  if [ -z "$USER_HOME" ] && command -v getent >/dev/null 2>&1; then
    USER_HOME="$(getent passwd "$(id -un)" 2>/dev/null | cut -d: -f6 || true)"
  fi
  if [ -n "$USER_HOME" ]; then
    DEFAULT_STATE_DIR="${USER_HOME}/.local/state"
  else
    DEFAULT_STATE_DIR="${APP_DIR}/.state"
  fi
fi
STATE_FILE="${STATE_FILE:-${DEFAULT_STATE_DIR}/grouchibot/health-alert.state}"
OOM_STATE_FILE="${OOM_STATE_FILE:-}"
WEBHOOK_URL="${ALERT_WEBHOOK_URL:-}"
TEST_MODE=0
DRY_RUN=0

usage() {
  cat << 'EOF'
Usage: scripts/health_alert.sh [options]

Checks systemd service state, RAM/swap pressure, root disk usage, and kernel
OOM events, and sends a Discord webhook notification when thresholds are crossed
or when an active alert recovers.

Options:
  --service <name>          Systemd service name (default: grouchibot)
  --disk-threshold <pct>    Alert when root filesystem usage >= pct (default: 80)
  --mem-threshold <pct>     Alert when RAM usage >= pct (default: 85)
  --swap-threshold <pct>    Alert when swap usage >= pct (default: 50)
  --cooldown <seconds>      Repeat alert cooldown for unchanged issues (default: 21600)
  --state-file <path>       Base path for per-service and OOM state files
                            (default: ${XDG_STATE_HOME:-$HOME/.local/state}/grouchibot/health-alert.state)
  --oom-state-file <path>   Override host-wide OOM cursor state file path
  --webhook-url <url>       Discord webhook URL (overrides ALERT_WEBHOOK_URL / .env)
  --test                    Send a test notification with current metrics and exit
  --dry-run                 Evaluate checks and print payload without sending or saving state
  -h, --help                Show this help message
EOF
}

is_uint() {
  [[ "$1" =~ ^[0-9]+$ ]]
}

require_pct() {
  local flag="$1"
  local value="$2"
  if ! is_uint "$value" || (( 10#$value < 1 || 10#$value > 100 )); then
    echo "Error: $flag must be an integer between 1 and 100 (got '$value')." >&2
    exit 1
  fi
}

require_arg() {
  local flag="$1"
  local remaining="$2"
  if [ "$remaining" -lt 2 ]; then
    echo "Error: $flag requires an argument." >&2
    exit 1
  fi
}

# Parse a single variable from .env without executing the file as shell code.
read_kv_var() {
  local file="$1"
  local key="$2"
  [ -f "$file" ] || return 0
  local line
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$file" | tail -n 1 || true)"
  [ -n "$line" ] || return 0
  local val="${line#*=}"
  val="${val#"${val%%[![:space:]]*}"}"
  val="${val%"${val##*[![:space:]]}"}"
  if [[ "$val" =~ ^\"([^\"]*)\"([[:space:]]*(#.*)?)?$ ]]; then
    val="${BASH_REMATCH[1]}"
  elif [[ "$val" =~ ^\'([^\']*)\'([[:space:]]*(#.*)?)?$ ]]; then
    val="${BASH_REMATCH[1]}"
  elif [[ "$val" == \#* ]]; then
    val=""
  else
    val="${val%%[[:space:]]#*}"
    val="${val%"${val##*[![:space:]]}"}"
  fi
  printf '%s' "$val"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --service)
      require_arg "$1" "$#"
      SERVICE_NAME="$2"
      shift 2
      ;;
    --disk-threshold)
      require_arg "$1" "$#"
      require_pct "$1" "$2"
      DISK_THRESHOLD="$(( 10#$2 ))"
      shift 2
      ;;
    --mem-threshold)
      require_arg "$1" "$#"
      require_pct "$1" "$2"
      MEM_THRESHOLD="$(( 10#$2 ))"
      shift 2
      ;;
    --swap-threshold)
      require_arg "$1" "$#"
      require_pct "$1" "$2"
      SWAP_THRESHOLD="$(( 10#$2 ))"
      shift 2
      ;;
    --cooldown)
      require_arg "$1" "$#"
      if ! is_uint "$2"; then
        echo "Error: --cooldown must be a non-negative integer (got '$2')." >&2
        exit 1
      fi
      COOLDOWN_SECONDS="$(( 10#$2 ))"
      shift 2
      ;;
    --state-file)
      require_arg "$1" "$#"
      STATE_FILE="$2"
      shift 2
      ;;
    --oom-state-file)
      require_arg "$1" "$#"
      OOM_STATE_FILE="$2"
      shift 2
      ;;
    --webhook-url)
      require_arg "$1" "$#"
      WEBHOOK_URL="$2"
      shift 2
      ;;
    --test)
      TEST_MODE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [ "$DRY_RUN" -eq 0 ]; then
  if [ -z "$WEBHOOK_URL" ]; then
    WEBHOOK_URL="$(read_kv_var "$APP_DIR/.env" "ALERT_WEBHOOK_URL")"
  fi

  if [ -z "$WEBHOOK_URL" ]; then
    echo "Error: ALERT_WEBHOOK_URL is not set (configure it in $APP_DIR/.env or pass --webhook-url)." >&2
    exit 1
  fi

  if [[ ! "$WEBHOOK_URL" =~ ^https://((canary|ptb)\.)?discord(app)?\.com/api/(v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9._-]+(\?[^[:space:]]+)?$ ]] \
     || [[ "$WEBHOOK_URL" =~ /webhooks/[0-9]+/\.\.?(\?|$) ]]; then
    echo "Error: ALERT_WEBHOOK_URL does not look like a valid Discord webhook URL." >&2
    exit 1
  fi

  if ! command -v curl >/dev/null 2>&1; then
    echo "Error: curl is required to send webhook alerts." >&2
    exit 1
  fi
fi

PYTHON_BIN="$(command -v python3 || true)"
if [ -z "$PYTHON_BIN" ] && [ -x "$APP_DIR/.venv/bin/python" ]; then
  PYTHON_BIN="$APP_DIR/.venv/bin/python"
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "Error: python3 is required to format JSON payloads." >&2
  exit 1
fi

if [ -z "$SERVICE_NAME" ] || [[ "$SERVICE_NAME" == -* ]] || [[ "$SERVICE_NAME" =~ [[:space:]] ]]; then
  echo "Error: --service must be a non-empty service name not starting with '-' or containing whitespace (got '$SERVICE_NAME')." >&2
  exit 1
fi

if [ -z "$STATE_FILE" ]; then
  echo "Error: --state-file must not be empty." >&2
  exit 1
fi

JOURNAL_ERR_FILE=""
cleanup_temp_files() {
  if [ -n "$JOURNAL_ERR_FILE" ]; then
    rm -f "$JOURNAL_ERR_FILE"
  fi
}
trap cleanup_temp_files EXIT

derive_scoped_state_path() {
  local base_path="$1"
  local suffix="$2"
  if [[ "$base_path" == *.state ]]; then
    printf '%s.%s.state' "${base_path%.state}" "$suffix"
  else
    printf '%s.%s' "$base_path" "$suffix"
  fi
}

SAFE_SERVICE_PREFIX="$(printf '%s' "$SERVICE_NAME" | tr -c 'A-Za-z0-9._-' '_')"
SERVICE_HASH="$(printf '%s' "$SERVICE_NAME" | sha256sum | awk '{print substr($1, 1, 8)}')"
SERVICE_STATE_FILE="$(derive_scoped_state_path "$STATE_FILE" "${SAFE_SERVICE_PREFIX}-${SERVICE_HASH}")"
if [ -z "$OOM_STATE_FILE" ]; then
  OOM_STATE_FILE="$(derive_scoped_state_path "$STATE_FILE" "oom")"
fi

canonicalize_path() {
  local p="$1"
  if command -v readlink >/dev/null 2>&1; then
    readlink -m -- "$p" 2>/dev/null || printf '%s' "$p"
  else
    printf '%s' "$p"
  fi
}

acquire_lock_on_fd() {
  local fd="$1"
  local lock_path="$2"
  local opened=0
  mkdir -p "$(dirname "$lock_path")" 2>/dev/null || true
  case "$fd" in
    8)
      if { exec 8>"$lock_path"; } 2>/dev/null; then
        opened=1
      fi
      ;;
    9)
      if { exec 9>"$lock_path"; } 2>/dev/null; then
        opened=1
      fi
      ;;
  esac
  if [ "$opened" -eq 1 ]; then
    if ! flock -w 30 "$fd"; then
      echo "Warning: Another health_alert.sh run is already in progress; skipping." >&2
      exit 0
    fi
  else
    echo "Warning: Unable to open lock file '$lock_path'; continuing without lock." >&2
  fi
}

if [ "$DRY_RUN" -eq 0 ] && [ "$TEST_MODE" -eq 0 ] && command -v flock >/dev/null 2>&1; then
  umask 077
  SERVICE_LOCK_FILE="$(canonicalize_path "${SERVICE_STATE_FILE}.lock")"
  OOM_LOCK_FILE="$(canonicalize_path "${OOM_STATE_FILE}.lock")"
  # Lock both the per-service and shared OOM state files in sorted order to avoid deadlocks
  # and serialize concurrent runs across services sharing an OOM cursor file.
  if [ "$SERVICE_LOCK_FILE" = "$OOM_LOCK_FILE" ] || [ "$SERVICE_LOCK_FILE" -ef "$OOM_LOCK_FILE" ]; then
    acquire_lock_on_fd 9 "$OOM_LOCK_FILE"
  else
    if [[ "$SERVICE_LOCK_FILE" < "$OOM_LOCK_FILE" ]]; then
      FIRST_LOCK_FILE="$SERVICE_LOCK_FILE"
      SECOND_LOCK_FILE="$OOM_LOCK_FILE"
    else
      FIRST_LOCK_FILE="$OOM_LOCK_FILE"
      SECOND_LOCK_FILE="$SERVICE_LOCK_FILE"
    fi
    acquire_lock_on_fd 8 "$FIRST_LOCK_FILE"
    if [ ! "$FIRST_LOCK_FILE" -ef "$SECOND_LOCK_FILE" ]; then
      acquire_lock_on_fd 9 "$SECOND_LOCK_FILE"
    fi
  fi
fi

NOW_TS="$(( 10#$(date -u +%s) ))"
HOSTNAME_LABEL="$(hostname -s 2>/dev/null || hostname || echo "vm")"

PREV_CONDITION_SIG="$(read_kv_var "$SERVICE_STATE_FILE" "PREV_CONDITION_SIG")"
LAST_ALERT_TS="$(read_kv_var "$SERVICE_STATE_FILE" "LAST_ALERT_TS")"
PREV_RESTART_CURSOR="$(read_kv_var "$SERVICE_STATE_FILE" "LAST_RESTART_CURSOR")"
PREV_OOM_CURSOR="$(read_kv_var "$OOM_STATE_FILE" "LAST_OOM_CURSOR")"
LAST_OOM_CHECK_TS="$(read_kv_var "$OOM_STATE_FILE" "LAST_OOM_CHECK_TS")"

if is_uint "$LAST_ALERT_TS"; then
  LAST_ALERT_TS=$(( 10#$LAST_ALERT_TS ))
else
  LAST_ALERT_TS=0
fi
if is_uint "$LAST_OOM_CHECK_TS"; then
  LAST_OOM_CHECK_TS=$(( 10#$LAST_OOM_CHECK_TS ))
else
  LAST_OOM_CHECK_TS=0
fi

CONDITION_KEYS=()
CONDITION_LINES=()
EVENT_LINES=()

# 1. Systemd service health
SERVICE_SUMMARY="unknown"
CURRENT_NRESTARTS=""
if command -v systemctl >/dev/null 2>&1; then
  if SYSTEMCTL_OUT="$(systemctl show -p LoadState -p ActiveState -p SubState -p NRestarts -p MemoryCurrent -- "$SERVICE_NAME" 2>&1)"; then
    LOAD_STATE=""
    ACTIVE_STATE=""
    SUB_STATE=""
    MEMORY_CURRENT=""
    while IFS='=' read -r k v; do
      case "$k" in
        LoadState) LOAD_STATE="$v" ;;
        ActiveState) ACTIVE_STATE="$v" ;;
        SubState) SUB_STATE="$v" ;;
        NRestarts) CURRENT_NRESTARTS="$v" ;;
        MemoryCurrent) MEMORY_CURRENT="$v" ;;
      esac
    done <<< "$SYSTEMCTL_OUT"

    SVC_MEM_LABEL="unknown"
    if is_uint "$MEMORY_CURRENT" && [ "$MEMORY_CURRENT" != "18446744073709551615" ]; then
      SVC_MEM_LABEL="$(awk -v bytes="$MEMORY_CURRENT" 'BEGIN { printf "%d MiB", int(bytes / 1048576) }')"
    fi

    RESTARTS_LABEL="${CURRENT_NRESTARTS:-0}"
    SERVICE_SUMMARY="${ACTIVE_STATE:-unknown} (${SUB_STATE:-unknown}), cgroup memory ${SVC_MEM_LABEL}, restarts ${RESTARTS_LABEL}"

    if [ "$LOAD_STATE" = "not-found" ]; then
      CONDITION_KEYS+=("service")
      CONDITION_LINES+=("Service \`${SERVICE_NAME}\` is not installed (\`LoadState=not-found\`).")
    elif [ "$ACTIVE_STATE" != "active" ] || [ "$SUB_STATE" != "running" ]; then
      CONDITION_KEYS+=("service")
      CONDITION_LINES+=("Service \`${SERVICE_NAME}\` is \`${ACTIVE_STATE:-unknown}/${SUB_STATE:-unknown}\` (expected \`active/running\`).")
    fi
  else
    SINGLE_ERR="$(printf '%s' "$SYSTEMCTL_OUT" | tr '\n' ' ' | cut -c1-160)"
    SERVICE_SUMMARY="check failed"
    CONDITION_KEYS+=("service")
    CONDITION_LINES+=("Unable to query systemd service \`${SERVICE_NAME}\`: ${SINGLE_ERR}")
  fi
else
  SERVICE_SUMMARY="systemctl missing"
  CONDITION_KEYS+=("service")
  CONDITION_LINES+=("\`systemctl\` command not found.")
fi

JOURNAL_AWK_PROGRAM='
BEGIN { count = 0; cursor = "" }
/^-- cursor: / { cursor = substr($0, 12); next }
{
  matched = 0
  if (mode == "restarts") {
    matched = (index($0, "Scheduled restart job, restart counter is at ") > 0)
  } else if (mode == "oom") {
    matched = (tolower($0) ~ /(out of memory:|killed process|oom-killer)/)
  }
  if (matched) {
    ring[count % 5] = $0
    count++
  }
}
END {
  printf "CURSOR=%s\nCOUNT=%d\n", cursor, count
  start = (count > 5) ? count - 5 : 0
  for (i = start; i < count; i++) {
    print ring[i % 5]
  }
}
'

J_CURSOR=""
J_MATCH_COUNT=0
J_MATCH_LINES=""
J_ERR_MSG=""

_stream_journalctl_once() {
  local mode="$1"
  shift

  J_CURSOR=""
  J_MATCH_COUNT=0
  J_MATCH_LINES=""
  J_ERR_MSG=""

  local err_file=""
  err_file="$(mktemp "${TMPDIR:-/tmp}/grouchibot-journal.XXXXXX" 2>/dev/null || true)"
  JOURNAL_ERR_FILE="$err_file"
  local stderr_target="${err_file:-/dev/null}"

  local awk_out=""
  local pipe_rc=0
  # Force English diagnostics so permission-error matching works under any locale,
  # and put --no-pager/-o before caller filters/positional matches for POSIXLY_CORRECT.
  if awk_out="$(LC_MESSAGES=C journalctl --no-pager -o short-iso "$@" 2>"$stderr_target" | awk -v mode="$mode" "$JOURNAL_AWK_PROGRAM")"; then
    pipe_rc=0
  else
    pipe_rc=$?
  fi

  local err_text=""
  local perm_error=0
  if [ -n "$err_file" ] && [ -s "$err_file" ]; then
    if grep -qE 'No journal files were opened due to insufficient permissions|Hint: You are currently not seeing messages from other users' "$err_file"; then
      perm_error=1
    fi
    err_text="$(head -c 512 "$err_file" | tr '\r\n' '  ' | cut -c1-200)"
    err_text="${err_text#"${err_text%%[![:space:]]*}"}"
    err_text="${err_text%"${err_text##*[![:space:]]}"}"
  fi
  if [ -n "$err_file" ]; then
    rm -f "$err_file"
    JOURNAL_ERR_FILE=""
  fi

  if [ "$pipe_rc" -ne 0 ] || [ "$perm_error" -eq 1 ]; then
    if [ -n "$err_text" ]; then
      J_ERR_MSG="$err_text"
    else
      J_ERR_MSG="journalctl exited with status ${pipe_rc}"
    fi
    return 1
  fi

  local line1="" line2=""
  {
    IFS= read -r line1 || true
    IFS= read -r line2 || true
    J_MATCH_LINES="$(cat)"
  } <<< "$awk_out"
  J_CURSOR="${line1#CURSOR=}"
  J_MATCH_COUNT="${line2#COUNT=}"
  if is_uint "$J_MATCH_COUNT"; then
    J_MATCH_COUNT=$(( 10#$J_MATCH_COUNT ))
  else
    J_MATCH_COUNT=0
  fi
  return 0
}

Q_CURSOR=""
Q_MATCH_COUNT=0
Q_MATCH_LINES=""

query_journal_stream() {
  local label="$1"
  local mode="$2"
  local cond_key="$3"
  local prev_cursor="$4"
  local fallback_since="$5"
  local match_expr="$6"
  shift 6

  local -a base_opts=("$@")
  local -a tail_match=()
  if [ -n "$match_expr" ]; then
    tail_match=("$match_expr")
  fi

  Q_CURSOR="$prev_cursor"
  Q_MATCH_COUNT=0
  Q_MATCH_LINES=""

  local query_ok=0
  if [ -n "$prev_cursor" ]; then
    if _stream_journalctl_once "$mode" "${base_opts[@]}" --after-cursor="$prev_cursor" --show-cursor "${tail_match[@]}"; then
      Q_CURSOR="${J_CURSOR:-$prev_cursor}"
      Q_MATCH_COUNT="$J_MATCH_COUNT"
      Q_MATCH_LINES="$J_MATCH_LINES"
      query_ok=1
    else
      local cursor_err="$J_ERR_MSG"
      if _stream_journalctl_once "$mode" "${base_opts[@]}" --since "$fallback_since" --show-cursor "${tail_match[@]}"; then
        echo "Warning: Failed to seek ${label} cursor (${cursor_err}); fell back to --since ${fallback_since}." >&2
        Q_CURSOR="$J_CURSOR"
        Q_MATCH_COUNT="$J_MATCH_COUNT"
        Q_MATCH_LINES="$J_MATCH_LINES"
        query_ok=1
      fi
    fi
  else
    if _stream_journalctl_once "$mode" "${base_opts[@]}" --since "$fallback_since" --show-cursor "${tail_match[@]}"; then
      Q_CURSOR="$J_CURSOR"
      Q_MATCH_COUNT="$J_MATCH_COUNT"
      Q_MATCH_LINES="$J_MATCH_LINES"
      query_ok=1
    fi
  fi

  if [ "$query_ok" -eq 0 ]; then
    if [ "$TEST_MODE" -eq 1 ]; then
      echo "Error: Failed to query ${label} via 'journalctl': ${J_ERR_MSG}" >&2
      echo "Hint: Ensure the cron account has journal-read access (e.g., member of 'systemd-journal' or 'adm')." >&2
      exit 1
    fi
    echo "Warning: Failed to query ${label} via 'journalctl': ${J_ERR_MSG}" >&2
    echo "Hint: Ensure the cron account has journal-read access (e.g., member of 'systemd-journal' or 'adm')." >&2
    CONDITION_KEYS+=("$cond_key")
    CONDITION_LINES+=("Unable to query ${label} via \`journalctl\`: ${J_ERR_MSG}")
  fi
}

LOOKBACK_FLOOR=$(( NOW_TS - 3600 ))
RESTART_LINES=""
NEW_RESTART_CURSOR="$PREV_RESTART_CURSOR"
OOM_LINES=""
NEW_OOM_CURSOR="$PREV_OOM_CURSOR"

if command -v journalctl >/dev/null 2>&1; then
  # 2. Automatic service restarts via journal cursor (unaffected by manual systemctl restart counter resets)
  query_journal_stream "service restarts" "restarts" "journal_restarts" \
    "$PREV_RESTART_CURSOR" "@${LOOKBACK_FLOOR}" "SYSLOG_IDENTIFIER=systemd" \
    -u "$SERVICE_NAME"
  NEW_RESTART_CURSOR="$Q_CURSOR"
  if [ "$Q_MATCH_COUNT" -gt 0 ]; then
    RESTART_LINES="$Q_MATCH_LINES"
    EVENT_LINES+=("Service \`${SERVICE_NAME}\` auto-restarted (${Q_MATCH_COUNT} time(s) since last check).")
  fi

  # 3. Kernel OOM killer check via cursor (avoids inclusive-second duplicates; falls back to lookback window)
  OOM_FALLBACK_TS="$LOOKBACK_FLOOR"
  if [ -z "$PREV_OOM_CURSOR" ] && [ "$LAST_OOM_CHECK_TS" -gt "$LOOKBACK_FLOOR" ] && [ "$LAST_OOM_CHECK_TS" -le "$NOW_TS" ]; then
    OOM_FALLBACK_TS="$LAST_OOM_CHECK_TS"
  fi
  query_journal_stream "kernel journal" "oom" "journal_oom" \
    "$PREV_OOM_CURSOR" "@${OOM_FALLBACK_TS}" "" \
    -k
  NEW_OOM_CURSOR="$Q_CURSOR"
  if [ "$Q_MATCH_COUNT" -gt 0 ]; then
    OOM_LINES="$Q_MATCH_LINES"
    EVENT_LINES+=("Kernel OOM killer activity detected in recent logs.")
  fi
else
  if [ "$TEST_MODE" -eq 1 ]; then
    echo "Error: 'journalctl' command not found; cannot inspect systemd logs." >&2
    exit 1
  fi
  echo "Warning: 'journalctl' command not found; cannot inspect systemd or kernel logs." >&2
  CONDITION_KEYS+=("journal")
  CONDITION_LINES+=("\`journalctl\` command not found; cannot inspect systemd or kernel logs.")
fi

# 4. RAM & swap usage from /proc/meminfo
read -r MEM_TOTAL_KB MEM_AVAIL_KB SWAP_TOTAL_KB SWAP_FREE_KB <<< "$(
  awk '
    /^MemTotal:/ { mt = $2 }
    /^MemAvailable:/ { ma = $2 }
    /^SwapTotal:/ { st = $2 }
    /^SwapFree:/ { sf = $2 }
    END { printf "%d %d %d %d\n", mt+0, ma+0, st+0, sf+0 }
  ' /proc/meminfo
)"

if [ "$MEM_TOTAL_KB" -gt 0 ]; then
  MEM_USED_KB=$(( MEM_TOTAL_KB - MEM_AVAIL_KB ))
  if [ "$MEM_USED_KB" -lt 0 ]; then
    MEM_USED_KB=0
  fi
  MEM_USED_PCT=$(( (MEM_USED_KB * 100) / MEM_TOTAL_KB ))
  MEM_USED_MIB=$(( MEM_USED_KB / 1024 ))
  MEM_TOTAL_MIB=$(( MEM_TOTAL_KB / 1024 ))
  MEM_SUMMARY="${MEM_USED_PCT}% (${MEM_USED_MIB}/${MEM_TOTAL_MIB} MiB)"
  if [ "$MEM_USED_PCT" -ge "$MEM_THRESHOLD" ]; then
    CONDITION_KEYS+=("mem")
    CONDITION_LINES+=("RAM usage at **${MEM_USED_PCT}%** (${MEM_USED_MIB}/${MEM_TOTAL_MIB} MiB >= ${MEM_THRESHOLD}%).")
  fi
else
  MEM_SUMMARY="unknown"
fi

if [ "$SWAP_TOTAL_KB" -gt 0 ]; then
  SWAP_USED_KB=$(( SWAP_TOTAL_KB - SWAP_FREE_KB ))
  if [ "$SWAP_USED_KB" -lt 0 ]; then
    SWAP_USED_KB=0
  fi
  SWAP_USED_PCT=$(( (SWAP_USED_KB * 100) / SWAP_TOTAL_KB ))
  SWAP_USED_MIB=$(( SWAP_USED_KB / 1024 ))
  SWAP_TOTAL_MIB=$(( SWAP_TOTAL_KB / 1024 ))
  SWAP_SUMMARY="${SWAP_USED_PCT}% (${SWAP_USED_MIB}/${SWAP_TOTAL_MIB} MiB)"
  if [ "$SWAP_USED_PCT" -ge "$SWAP_THRESHOLD" ]; then
    CONDITION_KEYS+=("swap")
    CONDITION_LINES+=("Swap usage at **${SWAP_USED_PCT}%** (${SWAP_USED_MIB}/${SWAP_TOTAL_MIB} MiB >= ${SWAP_THRESHOLD}%).")
  fi
else
  SWAP_SUMMARY="none configured"
fi

# 5. Root filesystem disk usage
read -r DISK_SIZE_KB DISK_USED_KB DISK_USED_PCT DISK_MOUNT <<< "$(
  df -P -k / | awk 'NR==2 { gsub(/%/, "", $(NF-1)); printf "%d %d %d %s\n", $(NF-4)+0, $(NF-3)+0, $(NF-1)+0, $(NF) }'
)"
DISK_USED_GIB="$(awk -v kb="$DISK_USED_KB" 'BEGIN { printf "%.1f", kb / 1048576 }')"
DISK_SIZE_GIB="$(awk -v kb="$DISK_SIZE_KB" 'BEGIN { printf "%.1f", kb / 1048576 }')"
DISK_SUMMARY="${DISK_USED_PCT}% (${DISK_USED_GIB}/${DISK_SIZE_GIB} GiB on ${DISK_MOUNT})"
if [ "$DISK_USED_PCT" -ge "$DISK_THRESHOLD" ]; then
  CONDITION_KEYS+=("disk")
  CONDITION_LINES+=("Disk usage at **${DISK_USED_PCT}%** (${DISK_USED_GIB}/${DISK_SIZE_GIB} GiB >= ${DISK_THRESHOLD}%).")
fi

CONDITION_SIG=""
if [ "${#CONDITION_KEYS[@]}" -gt 0 ]; then
  CONDITION_SIG="$(IFS=,; printf '%s' "${CONDITION_KEYS[*]}")"
fi

STATUS_BLOCK="$(cat <<EOF
• **Service (\`${SERVICE_NAME}\`):** ${SERVICE_SUMMARY}
• **RAM:** ${MEM_SUMMARY}
• **Swap:** ${SWAP_SUMMARY}
• **Disk:** ${DISK_SUMMARY}
EOF
)"

send_webhook() {
  local title="$1"
  local color="$2"
  local body="$3"
  local payload

  payload="$(
    EMBED_TITLE="$title" \
    EMBED_COLOR="$color" \
    EMBED_BODY="$body" \
    EMBED_FOOTER="Host: ${HOSTNAME_LABEL} | Service: ${SERVICE_NAME}" \
    "$PYTHON_BIN" - << 'PY'
import json
import os
from datetime import datetime, timezone

body = os.environ["EMBED_BODY"]
max_desc = 3900
if len(body) > max_desc:
    chunk = body[: max_desc - 8]
    if "\n" in chunk:
        chunk = chunk.rsplit("\n", 1)[0]
    chunk = chunk.rstrip("`")
    if chunk.count("```") % 2 == 1:
        body = chunk + "\n...\n```"
    else:
        body = chunk + "\n..."

payload = {
    "username": "Grouchibot VM Health",
    "allowed_mentions": {"parse": []},
    "embeds": [
        {
            "title": os.environ["EMBED_TITLE"][:256],
            "description": body,
            "color": int(os.environ["EMBED_COLOR"]),
            "footer": {"text": os.environ["EMBED_FOOTER"][:2048]},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    ],
}
print(json.dumps(payload))
PY
  )" || return 1

  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] Would POST to Discord webhook:"
    printf '%s\n' "$payload"
    return 0
  fi

  local escaped_url escaped_payload
  escaped_url="${WEBHOOK_URL//\\/\\\\}"
  escaped_url="${escaped_url//\"/\\\"}"
  escaped_payload="${payload//\\/\\\\}"
  escaped_payload="${escaped_payload//\"/\\\"}"
  printf 'url = "%s"\ndata-raw = "%s"\n' "$escaped_url" "$escaped_payload" \
    | curl -fsSg --max-time 10 --config - -H "Content-Type: application/json" >/dev/null
}

atomic_write_file() {
  local target_path="$1"
  local content="$2"

  if [ "$DRY_RUN" -eq 1 ]; then
    return 0
  fi

  local target_dir tmp_file
  target_dir="$(dirname "$target_path")"
  umask 077
  mkdir -p "$target_dir" || return 1
  tmp_file="$(mktemp "${target_path}.tmp.XXXXXX")" || return 1
  if ! printf '%s\n' "$content" > "$tmp_file"; then
    rm -f "$tmp_file"
    return 1
  fi
  if ! mv -f "$tmp_file" "$target_path"; then
    rm -f "$tmp_file"
    return 1
  fi
}

write_service_state() {
  local condition_sig="$1"
  local last_alert_ts="$2"
  local last_restart_cursor="$3"

  local svc_content
  svc_content="$(cat <<EOF
PREV_CONDITION_SIG=${condition_sig}
LAST_ALERT_TS=${last_alert_ts}
LAST_RESTART_CURSOR=${last_restart_cursor}
EOF
)"
  atomic_write_file "$SERVICE_STATE_FILE" "$svc_content"
}

write_oom_state() {
  local last_oom_cursor="$1"
  local oom_content="LAST_OOM_CURSOR=${last_oom_cursor}"
  atomic_write_file "$OOM_STATE_FILE" "$oom_content"
}

write_state() {
  local condition_sig="$1"
  local last_alert_ts="$2"
  local last_restart_cursor="$3"
  local last_oom_cursor="$4"

  write_service_state "$condition_sig" "$last_alert_ts" "$last_restart_cursor"
  write_oom_state "$last_oom_cursor"
}

ALL_WARNING_LINES=()
if [ "${#EVENT_LINES[@]}" -gt 0 ]; then
  ALL_WARNING_LINES+=("${EVENT_LINES[@]}")
fi
if [ "${#CONDITION_LINES[@]}" -gt 0 ]; then
  ALL_WARNING_LINES+=("${CONDITION_LINES[@]}")
fi

if [ "$TEST_MODE" -eq 1 ]; then
  TEST_BODY="**Test notification** from \`scripts/health_alert.sh\`."$'\n\n'"**Current Snapshot**"$'\n'"${STATUS_BLOCK}"
  if [ "${#ALL_WARNING_LINES[@]}" -gt 0 ]; then
    WARNINGS_TEXT="$(printf '• %s\n' "${ALL_WARNING_LINES[@]}")"
    TEST_BODY+=$'\n\n'"**Active Warnings**"$'\n'"${WARNINGS_TEXT}"
  fi
  send_webhook "Test: Grouchibot VM Health Check" "5793266" "$TEST_BODY"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] Test webhook notification not sent."
  else
    echo "Test webhook notification sent successfully."
  fi
  exit 0
fi

NEW_CONDITION_SIG="$PREV_CONDITION_SIG"
NEW_LAST_ALERT_TS="$LAST_ALERT_TS"
SHOULD_SEND_ALERT=0
SHOULD_SEND_RESOLVED=0

if [ "${#EVENT_LINES[@]}" -gt 0 ]; then
  SHOULD_SEND_ALERT=1
fi

if [ -n "$CONDITION_SIG" ]; then
  if [ "$CONDITION_SIG" != "$PREV_CONDITION_SIG" ]; then
    SHOULD_SEND_ALERT=1
  elif [ $(( NOW_TS - LAST_ALERT_TS )) -ge "$COOLDOWN_SECONDS" ]; then
    SHOULD_SEND_ALERT=1
  fi
elif [ -n "$PREV_CONDITION_SIG" ]; then
  SHOULD_SEND_RESOLVED=1
fi

if [ "$SHOULD_SEND_RESOLVED" -eq 1 ]; then
  RESOLVED_BODY="All monitored conditions are back within thresholds."$'\n\n'"**Current Snapshot**"$'\n'"${STATUS_BLOCK}"
  if send_webhook "Resolved: Grouchibot VM Health" "3066993" "$RESOLVED_BODY"; then
    NEW_CONDITION_SIG=""
    NEW_LAST_ALERT_TS=0
    if [ "$SHOULD_SEND_ALERT" -eq 1 ]; then
      # Persist only the cleared service condition state right away so a subsequent
      # Alert POST failure won't re-send Resolved, while leaving OOM state and prior
      # cursors untouched until Alert succeeds.
      if ! write_service_state "$NEW_CONDITION_SIG" "$NEW_LAST_ALERT_TS" "$PREV_RESTART_CURSOR"; then
        echo "Warning: Failed to persist cleared condition state to '$SERVICE_STATE_FILE'; continuing with alert delivery." >&2
      fi
    fi
  else
    echo "Error: Failed to deliver Discord recovery webhook." >&2
    exit 1
  fi
fi

if [ "$SHOULD_SEND_ALERT" -eq 1 ]; then
  ISSUES_TEXT="$(printf '• %s\n' "${ALL_WARNING_LINES[@]}")"
  ALERT_BODY="**Issues Detected**"$'\n'"${ISSUES_TEXT}"$'\n\n'"**Current Snapshot**"$'\n'"${STATUS_BLOCK}"
  if [ -n "$RESTART_LINES" ]; then
    ALERT_BODY+=$'\n\n**Recent Auto-Restart Logs**\n```text\n'"${RESTART_LINES}"$'\n```'
  fi
  if [ -n "$OOM_LINES" ]; then
    ALERT_BODY+=$'\n\n**Recent Kernel OOM Logs**\n```text\n'"${OOM_LINES}"$'\n```'
  fi
  if send_webhook "Alert: Grouchibot VM Health" "15158332" "$ALERT_BODY"; then
    NEW_CONDITION_SIG="$CONDITION_SIG"
    if [ -n "$CONDITION_SIG" ]; then
      NEW_LAST_ALERT_TS="$NOW_TS"
    else
      NEW_LAST_ALERT_TS=0
    fi
  else
    echo "Error: Failed to deliver Discord alert webhook." >&2
    exit 1
  fi
fi

write_state "$NEW_CONDITION_SIG" "$NEW_LAST_ALERT_TS" "$NEW_RESTART_CURSOR" "$NEW_OOM_CURSOR"
