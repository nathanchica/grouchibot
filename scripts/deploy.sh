#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="${SERVICE_NAME:-grouchibot}"
SYNC_MODE="none"

usage() {
  cat << 'EOF'
Usage: scripts/deploy.sh [--sync none|guild|global] [--service <name>]

Cleans up stale bytecode and pip temp/cache files, updates the Python
virtualenv if requirements.txt changed, runs alembic upgrade head,
optionally syncs Discord slash commands, restarts the systemd service, and
verifies it stays running.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --sync)
      if [ "$#" -lt 2 ]; then
        echo "Error: --sync requires an argument (none, guild, or global)." >&2
        exit 1
      fi
      SYNC_MODE="$2"
      shift 2
      ;;
    --service)
      if [ "$#" -lt 2 ]; then
        echo "Error: --service requires a systemd service name." >&2
        exit 1
      fi
      SERVICE_NAME="$2"
      shift 2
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

case "$SYNC_MODE" in
  none|guild|global) ;;
  *)
    echo "Error: Invalid --sync mode '$SYNC_MODE' (expected none, guild, or global)." >&2
    exit 1
    ;;
esac

cleanup_temp_files() {
  echo "Cleaning up stale bytecode and pip temp/cache files..."
  find "$APP_DIR" \
    \( -path "$APP_DIR/.venv" -o -path "$APP_DIR/.git" \) -prune -o \
    -type d -name "__pycache__" -prune -exec rm -rf {} + -o \
    -type f \( -name "*.pyc" -o -name "*.pyo" \) -exec rm -f {} +

  if [ -n "${HOME:-}" ] && [ -d "$HOME/.cache/pip" ]; then
    rm -rf "$HOME/.cache/pip"
  fi

  find /tmp -maxdepth 1 -user "$(id -un)" -name "pip-*" -exec rm -rf {} + 2>/dev/null || true
}

run_database_migrations() {
  local alembic_config="$APP_DIR/alembic.ini"
  if [ ! -f "$alembic_config" ]; then
    echo "Error: $alembic_config is missing." >&2
    exit 1
  fi

  local migration_report_file
  migration_report_file="$(mktemp)"

  echo "Running database migrations (alembic upgrade head)..."
  local exit_code=0
  (
    cd "$APP_DIR" &&
    ALEMBIC_MIGRATION_REPORT_FILE="$migration_report_file" \
      "$APP_DIR/.venv/bin/python" -m alembic -c "$alembic_config" upgrade head
  ) || exit_code=$?

  if [ "$exit_code" -ne 0 ]; then
    rm -f "$migration_report_file"
    exit "$exit_code"
  fi

  local migration_metadata=""
  if [ -s "$migration_report_file" ]; then
    migration_metadata="$(
      python3 - "$migration_report_file" << 'PY' || true
import json
import sys
from pathlib import Path

report_path = Path(sys.argv[1])
try:
    data = json.loads(report_path.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    print(f"Warning: Could not parse migration report ({exc}).", file=sys.stderr)
    sys.exit(0)

if not isinstance(data, dict):
    sys.exit(0)

status = data.get("status")
if status not in {"applied", "up_to_date"}:
    sys.exit(0)

before_heads = [str(x) for x in (data.get("before_heads") or []) if x]
applied = [str(x) for x in (data.get("applied_revisions") or []) if x]
after_heads = [str(x) for x in (data.get("after_heads") or []) if x]

payload = {
    "status": status,
    "before_heads": before_heads,
    "applied_revisions": applied,
    "after_heads": after_heads,
}

if status == "applied":
    before_label = ", ".join(before_heads) if before_heads else "base"
    after_label = ", ".join(after_heads) if after_heads else ", ".join(applied)
    count = len(applied)
    noun = "migration" if count == 1 else "migrations"
    print(f"SUMMARY=Database migration succeeded: {count} {noun} applied ({before_label} -> {after_label}).")
else:
    head_label = ", ".join(after_heads)
    suffix = f" Current revision: {head_label}." if head_label else ""
    print(f"SUMMARY=Database migrations are up to date.{suffix}")

print("JSON=" + json.dumps(payload, separators=(",", ":")))
PY
    )"
  fi
  rm -f "$migration_report_file"

  local summary_line=""
  local json_line=""
  if [ -n "$migration_metadata" ]; then
    summary_line="$(printf '%s\n' "$migration_metadata" | sed -n 's/^SUMMARY=//p' | head -n 1)"
    json_line="$(printf '%s\n' "$migration_metadata" | sed -n 's/^JSON=//p' | head -n 1)"
  fi

  if [ -n "$summary_line" ]; then
    echo "$summary_line"
  else
    echo "Database migrations are up to date."
  fi

  if [ "${DEPLOY_OUTPUT_JSON:-0}" = "1" ]; then
    if [ -n "$json_line" ]; then
      echo "DEPLOY_MIGRATION_JSON=$json_line"
    else
      echo 'DEPLOY_MIGRATION_JSON={"status":"succeeded","before_heads":[],"applied_revisions":[],"after_heads":[]}'
    fi
  fi
}

if [ ! -f "$APP_DIR/.env" ]; then
  echo "Error: $APP_DIR/.env is missing. Create it from .env.example before deploying." >&2
  exit 1
fi

cleanup_temp_files

if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  echo "Creating virtualenv at $APP_DIR/.venv..."
  python3 -m venv "$APP_DIR/.venv"
fi

REQ_FILE="$APP_DIR/requirements.txt"
REQ_HASH_FILE="$APP_DIR/.venv/.requirements.sha256"
CURRENT_REQ_HASH="$(sha256sum "$REQ_FILE" | awk '{print $1}')"
INSTALLED_REQ_HASH=""
if [ -f "$REQ_HASH_FILE" ]; then
  INSTALLED_REQ_HASH="$(cat "$REQ_HASH_FILE")"
fi

if [ "$CURRENT_REQ_HASH" != "$INSTALLED_REQ_HASH" ]; then
  echo "requirements.txt changed (or first deploy); installing dependencies..."
  "$APP_DIR/.venv/bin/python" -m pip install --no-cache-dir -r "$REQ_FILE"
  printf '%s\n' "$CURRENT_REQ_HASH" > "$REQ_HASH_FILE"
else
  echo "requirements.txt unchanged; skipping pip install."
fi

run_database_migrations

case "$SYNC_MODE" in
  none)
    echo "Skipping slash command sync."
    ;;
  guild)
    echo "Syncing slash commands to DISCORD_GUILD_ID from .env..."
    "$APP_DIR/.venv/bin/python" "$APP_DIR/sync.py"
    ;;
  global)
    echo "Syncing slash commands globally..."
    "$APP_DIR/.venv/bin/python" "$APP_DIR/sync.py" --global
    ;;
esac

UNIT_SRC="$APP_DIR/grouchibot.service"
UNIT_DST="/etc/systemd/system/${SERVICE_NAME}.service"
if [ -f "$UNIT_SRC" ] && [ -f "$UNIT_DST" ] && ! cmp -s "$UNIT_SRC" "$UNIT_DST"; then
  echo "Notice: $UNIT_SRC differs from $UNIT_DST; update the systemd unit manually if needed."
fi

echo "Restarting ${SERVICE_NAME}.service..."
if ! sudo -n systemctl restart "$SERVICE_NAME"; then
  echo "Error: Passwordless sudo failed for 'systemctl restart $SERVICE_NAME'. See docs/Deployment.md." >&2
  exit 1
fi

echo "Waiting for ${SERVICE_NAME}.service to stabilize..."
sleep 5

ACTIVE_STATE="$(systemctl show -p ActiveState --value "$SERVICE_NAME")"
SUB_STATE="$(systemctl show -p SubState --value "$SERVICE_NAME")"
if [ "$ACTIVE_STATE" != "active" ] || [ "$SUB_STATE" != "running" ]; then
  echo "Error: ${SERVICE_NAME}.service failed health check (ActiveState=$ACTIVE_STATE, SubState=$SUB_STATE)." >&2
  journalctl -u "$SERVICE_NAME" -n 40 --no-pager >&2 || true
  exit 1
fi

echo "Deploy succeeded: ${SERVICE_NAME}.service is $ACTIVE_STATE ($SUB_STATE)."
