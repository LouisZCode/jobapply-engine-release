#!/usr/bin/env bash
# RB-1 health check — launchd (<label_prefix>.jobhealth, 09:00 daily and at login) reads
# output/health_status.json (written by health_update.py from run_scheduled.sh /
# run_mail_sweep.sh) and alerts via a macOS notification when either scheduled
# job looks unhealthy:
#   (a) the scheduled round did not run — decided ONLY by `round_summary.py missed`, which
#       knows the installed schedule time (so a login at 05:10 or a 20:00 schedule never
#       alarms); one notification and one `round_missed` event per missed night, the last
#       alerted time kept in output/health_alerts.json
#   (b) the sweep's last_ok_end is more than 26h old
#   (c) either job's last_rc is nonzero, or the newest round ended unexpectedly
#   (d) RESULT-001: the newest round ended cleanly but started no search, left searches
#       unfinished, or has a submission without a confirmation. A day without a match is fine.
# The same (b)/(c) alert is notified once a day, however often the Mac is signed in to.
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

MISSED="" LAST=""
if [[ -f "$DIR/round_summary.py" ]]; then
  MISSED="$(python3 "$DIR/round_summary.py" missed --data "$DATA_ROOT" 2>/dev/null)"
  LAST="$(python3 "$DIR/round_summary.py" last --data "$DATA_ROOT" 2>/dev/null)"
fi

OUT=$(python3 - "$STATUS" "$MAIL_STEPS" "$MISSED" "$LAST" "$DATA_ROOT/output/health_alerts.json" <<'PYEOF'
import datetime
import json
import sys

def parsed(text):
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


path = sys.argv[1]
missed, last = parsed(sys.argv[3]), parsed(sys.argv[4])
seen_path = sys.argv[5]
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

if missed.get("missed"):
    alerts.append("the scheduled round did not run (expected {})".format(missed["expected_at"]))
elif last.get("code") == "crashed":
    alerts.append("the last round ended unexpectedly (started {})".format(last.get("started_at")))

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
    if rc not in (None, 0, 74):   # 74: the user pressed Stop, nothing is broken
        alerts.append("{} last_rc={}".format(job_name, rc))

# RESULT-001: rc 0 is not a result. Only for a round that ended cleanly; the rest is above.
if not alerts or all(a.startswith("mail sweep") or a.startswith("sweep ") for a in alerts):
    outcome, unsure = last.get("outcome"), last.get("unresolved")
    if outcome == "needs_review":
        alerts.append("{} submission(s) without a confirmation. Check before you apply again".format(unsure))
    elif outcome == "blocked":
        why = last.get("reason") if last.get("code") not in ("ok", "no_match") else ""
        alerts.append("no search started" + (": " + str(why) if why else ""))
    elif outcome == "partial":
        alerts.append("{} of {} searches finished".format(last.get("queries_done"), last.get("queries_planned")))

if alerts:
    print("ALERT: " + " | ".join(alerts))
else:
    print("OK: apply and sweep healthy" if mail_on else "OK: apply healthy (mail steps are off)")

# Line 2: the notification to show (empty = none). Line 3: a newly missed night for telemetry.
try:
    with open(seen_path) as f:
        seen = parsed(f.read())
except OSError:
    seen = {}
note, event = "", ""
others = [a for a in alerts if not a.startswith("the scheduled round did not run")]
if missed.get("missed") and seen.get("missed") != missed["expected_at"]:
    seen["missed"] = missed["expected_at"]
    note = "Last night's round did not run. Open JobApply and press Run now."
    event = "{} {}".format(missed["expected_at"], missed.get("why_code") or "unknown")
elif others:
    text = " | ".join(others)
    if apply.get("last_rc") == 72:
        text = "JobApply could not start: sign in to LinkedIn"
    if seen.get("other") != today + " " + text:
        seen["other"] = today + " " + text
        note = text
if note:
    try:
        with open(seen_path, "w") as f:
            json.dump(seen, f)
    except OSError:
        pass
print(note)
print(event)
PYEOF
)

RESULT="" NOTE="" MISSED_AT="" MISSED_WHY=""
{ read -r RESULT; read -r NOTE; read -r MISSED_AT MISSED_WHY; } <<< "$OUT"

echo "$(date '+%Y-%m-%d %H:%M:%S') $RESULT" >> "$LOG"

if [[ -n "$NOTE" ]]; then
  notify "$NOTE"
fi
if [[ -n "$MISSED_AT" && -f "$DIR/telemetry.py" ]]; then
  python3 "$DIR/telemetry.py" missed --expected-at "$MISSED_AT" --why "$MISSED_WHY" </dev/null >>"$LOG" 2>&1 || true
fi

exit 0
