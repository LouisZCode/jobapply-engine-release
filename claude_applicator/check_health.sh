#!/usr/bin/env bash
# RB-1 health check — launchd (<label_prefix>.jobhealth, 09:00 daily) reads
# output/health_status.json (written by health_update.py from run_scheduled.sh /
# run_mail_sweep.sh) and alerts via a macOS notification when either scheduled
# job looks unhealthy:
#   (a) the apply run's last_ok_end isn't today (05:01 run failed or the Mac
#       never woke to fire it — this script runs at 09:00, well after it should
#       have finished)
#   (b) the sweep's last_ok_end is more than 26h old
#   (c) either job's last_rc is nonzero
# MAILRUN-001: (b) and the sweep half of (c) only apply while `MAIL_STEPS: on` is set in
# run_config.txt (default off — the round runs no mail steps, so a missing or old sweep
# entry is not a problem). Read the same way run_scheduled.sh reads it.
# A user with NO daily round loaded in launchd has nothing to check: the script writes
# one `SKIP:` line and ends (no notification, and bind_user.sh is not run, so a stray
# health job can never re-point the engine's links at that user). Only launchd's plain
# "could not find service" answer (rc 113) counts as 'no round'; any other answer, or no
# launchctl at all, means 'cannot tell' and the check runs as always.
# Always appends one status line to output/health_check.log; always exits 0
# (a health check must never itself become a thing that needs checking).
set -uo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# MULTI-001: per-user data root (defaults to this script's dir = today's location).
DATA_ROOT="${JOBAPPLY_DATA:-$DIR}"
STATUS="$DATA_ROOT/output/health_status.json"
LOG="$DATA_ROOT/output/health_check.log"

# No round scheduled for this user = nothing to check (see the header). The label is the
# one setup.sh --schedule gives the round: com.<mac user>.jobapply[-<jobapply user>].
ROUND_LABEL="com.$(id -un).jobapply${JOBAPPLY_USER:+-$JOBAPPLY_USER}"
if command -v launchctl >/dev/null 2>&1; then
  launchctl print "gui/$(id -u)/$ROUND_LABEL" >/dev/null 2>&1
  if [[ $? -eq 113 ]]; then
    mkdir -p "$DATA_ROOT/output"
    echo "$(date '+%Y-%m-%d %H:%M:%S') SKIP: no daily round is scheduled for this user ($ROUND_LABEL is not loaded) — nothing to check" >> "$LOG"
    exit 0
  fi
fi

# MULTI-002b: bind the engine directory to THIS user's files before reading anything
# (fails with a clear message when the user's rendered CLAUDE.md is missing — a health
# check must not report on another user's state either).
bash "$DIR/bind_user.sh" || exit 1
mkdir -p "$DATA_ROOT/output"

notify() {
  [[ -n "${JOBAPPLY_NO_NOTIFY:-}" ]] && return 0   # test hook (same as run_scheduled.sh): never buzz the dev Mac from the test suite
  local msg=${1//[\"\\]/}   # strip quotes/backslashes — $1 is interpolated into AppleScript
  /usr/bin/osascript -e "display notification \"$msg\" with title \"JobApply\"" >/dev/null 2>&1 || true
}

MAIL_STEPS_RAW=$(sed -n 's/^MAIL_STEPS:[[:space:]]*\([^[:space:]]*\).*/\1/p' "$DATA_ROOT/run_config.txt" 2>/dev/null | head -1 | tr 'A-Z' 'a-z')
if [[ "$MAIL_STEPS_RAW" == "on" ]]; then MAIL_STEPS=on; else MAIL_STEPS=off; fi

RESULT=$(python3 - "$STATUS" "$MAIL_STEPS" <<'PYEOF'
import datetime
import json
import sys

path = sys.argv[1]
mail_on = sys.argv[2] == "on"
try:
    with open(path) as f:
        state = json.load(f)
except Exception:
    state = {}

today = datetime.date.today().isoformat()
now = datetime.datetime.now()
alerts = []

apply = state.get("apply", {})
sweep = state.get("sweep", {})

apply_ok = (apply.get("last_ok_end") or "")[:10]
if apply_ok != today:
    alerts.append("apply run did not complete OK today (last_ok_end={})".format(
        apply.get("last_ok_end") or "never"))

sweep_ok_raw = sweep.get("last_ok_end")
sweep_stale = mail_on
if mail_on and sweep_ok_raw:
    try:
        sweep_ok_dt = datetime.datetime.fromisoformat(sweep_ok_raw)
        sweep_stale = (now - sweep_ok_dt) > datetime.timedelta(hours=26)
    except Exception:
        sweep_stale = True
if sweep_stale:
    alerts.append("mail sweep last_ok_end older than 26h (last_ok_end={})".format(
        sweep_ok_raw or "never"))

jobs = (("apply", apply), ("sweep", sweep)) if mail_on else (("apply", apply),)
for job_name, entry in jobs:
    rc = entry.get("last_rc")
    if rc not in (None, 0):
        alerts.append("{} last_rc={}".format(job_name, rc))

if alerts:
    print("ALERT: " + " | ".join(alerts))
else:
    print("OK: apply and sweep healthy" if mail_on else "OK: apply healthy (mail steps are off)")
PYEOF
)

echo "$(date '+%Y-%m-%d %H:%M:%S') $RESULT" >> "$LOG"

if [[ "$RESULT" == ALERT:* ]]; then
  notify "${RESULT#ALERT: }"
fi

exit 0
