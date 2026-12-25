#!/usr/bin/env bash
# The reply check, before and after the daily round: inbox_reader/check_replies.py reads Gmail, the user's
# AI (no tools) says what each job email means, and the answers land on the applications.
# When it fails, run_scheduled.sh runs the rule-based run_mail_sweep.sh instead.
#
# Shares output/.sweep.lock with run_mail_sweep.sh so the two never work on the same mail at
# once. Heartbeats to output/launchd_mail.log; health domain "sweep".
set -uo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# MULTI-001: per-user data root (heartbeat log, sweep lock, health_status.json).
# Default = script dir = today's behavior byte-identical when JOBAPPLY_DATA unset.
DATA_ROOT="${JOBAPPLY_DATA:-$DIR}"
# MULTI-002b: bind the engine directory to THIS user's files (MAIL_AGENT.md, user_mail.json,
# tokens, ...) before the agent reads them; fails with a clear message when the user's
# rendered CLAUDE.md is missing.
bash "$DIR/bind_user.sh" || exit 1
LOG_DIR="$DATA_ROOT/output"; mkdir -p "$LOG_DIR"
HEARTBEAT="$LOG_DIR/launchd_mail.log"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
notify() {
  local msg=${1//[\"\\]/}
  /usr/bin/osascript -e "display notification \"$msg\" with title \"JobApply\"" >/dev/null 2>&1 || true
}

# --- lock: same domain as run_mail_sweep.sh (mkdir-atomic; stale-pid aware) ---
LOCKDIR="$LOG_DIR/.sweep.lock"
acquire_lock() {
  local lockdir="$1"
  if mkdir "$lockdir" 2>/dev/null; then
    echo $$ > "$lockdir/pid"
    return 0
  fi
  local pid
  pid=$(cat "$lockdir/pid" 2>/dev/null || echo "")
  if [[ -z "$pid" ]]; then
    sleep 1
    pid=$(cat "$lockdir/pid" 2>/dev/null || echo "")
  fi
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    return 1
  fi
  rm -rf "$lockdir"
  if mkdir "$lockdir" 2>/dev/null; then
    echo $$ > "$lockdir/pid"
    return 0
  fi
  return 1
}

LOCKED=0
LOCK_DEADLINE=$(( $(date +%s) + 60 ))
while true; do
  if acquire_lock "$LOCKDIR"; then
    LOCKED=1
    break
  fi
  [[ $(date +%s) -ge $LOCK_DEADLINE ]] && break
  sleep 5
done

if [[ "$LOCKED" -ne 1 ]]; then
  echo "[lock] mail sweep/agent already running — skipping" | tee -a "$HEARTBEAT"
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" sweep 0 "skipped: mail lock held" || true
  exit 0
fi
trap 'rm -rf "$LOCKDIR"' EXIT

JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" sweep start || true
echo "===== mail-AGENT START @ $(date '+%Y-%m-%d %H:%M:%S %Z') =====" >> "$HEARTBEAT"

cd "$DIR"
# MAILRUN-001 (2026-12-25): the AI only reads text and answers; check_replies.py checks each
# answer and does the filing. The old agent had a shell and the browser while reading mail
# written by strangers.
"$DIR/inbox_reader/.venv/bin/python" "$DIR/inbox_reader/check_replies.py" >> "$HEARTBEAT" 2>&1
RC=$?

"$DIR/db_report.sh" >/dev/null 2>&1 || true
echo "===== mail-AGENT END   @ $(date '+%Y-%m-%d %H:%M:%S %Z')  rc=$RC =====" >> "$HEARTBEAT"

JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" sweep "$RC" "reply check rc=$RC" || true
if [[ "$RC" -ne 0 ]]; then
  notify "The email check did not finish. It tries again with the next run."
fi

exit "$RC"
