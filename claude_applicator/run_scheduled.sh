#!/usr/bin/env bash
# Scheduled entry point, fired by the launchd LaunchAgent (<label_prefix>.jobapply,
# generated at setup — see PRODUCT_INVENTORY.md).
#
# Cold-open (or reuse) the logged-in Chrome, ACTIVELY verify the LinkedIn session by probing
# /feed over CDP, then run the apply routine headless via the worker (claude or pi — see
# run_config.txt, STEP 3). See claude_applicator/CLAUDE.md.
set -uo pipefail

# Keep the Mac FULLY awake for the entire run. An idle Mac here sleeps ~1 min after
# launchd fires (AC `sleep` timer is 1 min); on 2026-06-11 that let the routine thaw only
# ~1 min per 15-min DarkWake and take 1.5h for a single apply. Re-exec once under
# caffeinate (-d display, -i idle, -m disk, -s system[AC], -u user-active); the guard var
# stops an infinite re-exec loop. Covers scheduled AND manual runs.
if [[ -z "${JOBAPPLY_CAFFEINATED:-}" ]]; then
  export JOBAPPLY_CAFFEINATED=1
  exec /usr/bin/caffeinate -dimsu "$0" "$@"
fi

# Script-relative, so the same file works from the production checkout AND a test
# worktree (P1 branch) without operating on the wrong directory's state.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# MULTI-001: per-user data root (run logs, costs.csv, health_status.json, run_config.txt).
# Defaults to this script's dir = today's behavior byte-identical when JOBAPPLY_DATA unset.
DATA_ROOT="${JOBAPPLY_DATA:-$DIR}"
# BRAIN-001a: the AI that runs applications is a setting — worker_lib.sh reads
# WORKER/WORKER_MODEL from the user's run_config.txt (fresh per call) and launches the
# selected harness, exporting JOBAPPLY_WORKER/JOBAPPLY_WORKER_MODEL for the DB stamping.
source "$DIR/worker_lib.sh"
# RENDER-001 Proposal-1 (owner pick "p1", 2026-12-13): refresh the user's rendered program
# BEFORE bind_user.sh's missing-check — a rendered CLAUDE.md missing or older than its
# template / the user's profile.yaml is re-rendered here (TL-050: template changes never
# reached existing users' programs). A failed refresh stops the round like the other
# preflight stops: health note + rc 66, no worker. Legacy layout (JOBAPPLY_DATA unset)
# skips quietly — render_templates.py would write into the repo (see refresh_program.sh).
source "$DIR/refresh_program.sh"
# ANY-USER-001 C5: one line per round in <data>/output/rounds.jsonl (round_summary.py), on
# every exit path. Best effort: bounded by the script's own timeout, never changes the rc.
round_summary_step() {   # $1 = rc, $2 = round ts, then extra round_summary.py arguments
  [[ -f "$DIR/round_summary.py" ]] || return 0
  local rc="$1" ts="$2"
  shift 2
  python3 "$DIR/round_summary.py" write --ts "$ts" --rc "$rc" --data "$DATA_ROOT" \
    --run-log "$DATA_ROOT/output/run_${ts}.log" --run-log "$DIR/output/run_${ts}.log" "$@" </dev/null || true
}
if ! refresh_program; then
  EARLY_TS=$(date +%Y%m%d_%H%M%S)
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 66 "program refresh failed: your saved program could not be refreshed — open Profile and press Save, then try again" || true
  round_summary_step 66 "$EARLY_TS"
  exit 66
fi
# MULTI-002b: bind the engine directory to THIS user's files (repo-relative personal
# files become symlinks into the data root) before anything below reads one. Exits 1
# with a clear message when the user's rendered CLAUDE.md is missing — never continue a
# run that would use another user's (or the repo default's) files.
bash "$DIR/bind_user.sh" || { round_summary_step 1 "$(date +%Y%m%d_%H%M%S)" --code setup_incomplete; exit 1; }
# Where the worker reads the run switches from: the user's run_config.txt when a data
# root is set (absolute), the repo-relative file exactly as before when unset.
RUN_CONFIG_PROMPT="${JOBAPPLY_DATA:+$JOBAPPLY_DATA/}run_config.txt"
# Cross-checkout guard: the mkdir-lock below can't see across checkouts. When running
# from anywhere OTHER than production, refuse to start while production's apply lock is
# held by a live process (a test run overlapping the scheduled prod run = double-apply
# risk). Derived from this script's own location (no hard-coded install path) — in a
# single-checkout product install DIR always equals PROD_APPLICATOR, so this is a no-op;
# it only bites in a dev setup with a second worktree pointed at the same DB/lock dir.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROD_APPLICATOR="$SCRIPT_DIR"
if [[ "$DIR" != "$PROD_APPLICATOR" ]]; then
  PROD_PID=$(cat "$PROD_APPLICATOR/output/.apply.lock/pid" 2>/dev/null || echo "")
  if [[ -n "$PROD_PID" ]] && kill -0 "$PROD_PID" 2>/dev/null; then
    echo "[lock] PRODUCTION apply run is live (pid $PROD_PID) — refusing to run from $DIR"
    exit 0
  fi
fi
LOG_DIR="$DATA_ROOT/output"; mkdir -p "$LOG_DIR"
# BRAIN-003 Stage 3a / PORT-001: drop any port report from an EARLIER run before this
# run's launcher writes a fresh one — below, "the file exists" then means "written by
# THIS run's launch_chrome.sh" (no mtime math needed). Deleting is safe: the launcher
# reuses our own Chrome wherever it finds it in its walk, so no relaunch — and no port
# change — can be lost by deleting the report of a run that already ended.
rm -f "$DATA_ROOT/output/cdp_port"
TS=$(date +%Y%m%d_%H%M%S)
export JOBAPPLY_ROUND_ID="$TS"   # ANY-USER-001 C2/C3: the round's decision lines carry it
LOG="$LOG_DIR/scheduled_${TS}.log"
# BROWSER-001 (2026-12-03): ONE browser-tool report per round — brains' self-test appends
# its verdict section here (STEP 2b), rails' guard appends `- HH:MM:SS BLOCKED
# browser-by-script (…)` lines whenever a worker tries to drive Chrome by script, and the
# wrapper stops the round on either signal (rc 67 self-test fail / rc 68 browser-by-script
# after an attempt). Set and exported BEFORE any worker (and its guard) can run.
JOBAPPLY_BROWSER_REPORT="$LOG_DIR/browser_report_${TS}.md"
export JOBAPPLY_BROWSER_REPORT
# PORT-001: the configured DevTools port; STEP 1 may report a different (walked-up) one
# and overwrite PORT below.
CONFIGURED_PORT="${JOBAPPLY_CDP_PORT:-9222}"
PORT="$CONFIGURED_PORT"
exec > >(tee "$LOG") 2>&1

echo "===== scheduled run @ $(date '+%Y-%m-%d %H:%M:%S %Z') ====="

# --- RB-1 notify helper: best-effort macOS notification, never fails the script ---
notify() {
  [[ -n "${JOBAPPLY_NO_NOTIFY:-}" ]] && return 0   # test hook: never buzz the dev Mac from the test suite
  local msg=${1//[\"\\]/}   # strip quotes/backslashes — $1 is interpolated into AppleScript
  /usr/bin/osascript -e "display notification \"$msg\" with title \"JobApply\"" >/dev/null 2>&1 || true
}

# --- CAP-001 (b): the round stops itself. worker_lib.sh's tl_* functions own the mechanism
# (the limit, the watchdog, stopping a step and everything it started); this wrapper only
# starts the steps that can hang through tl_run and ends the round when one was stopped.
# Limit: JOBAPPLY_ROUND_MAX_SECONDS (test knob) > ROUND_MAX_MINUTES in run_config.txt > 180
# minutes; 0 or a non-number never means "no limit". Stop code 71. ---
tl_init ROUND_MAX_MINUTES 180 "${JOBAPPLY_ROUND_MAX_SECONDS:-}" round
TIME_LIMIT_NOTE=""
time_limit_mail_health() {   # a killed mail step never wrote its own end line
  if (( TL_USER_STOP )); then
    JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" sweep 74 "stopped by the user" || true
    return 0
  fi
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" sweep 71 "stopped by the round time limit" || true
}
time_limit_exit_early() {    # the limit stopped a step before any application work: end the round here
  if (( TL_USER_STOP )); then   # STOP-001: the user's own stop is no failure to notify about
    JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 74 "stopped by the user — 0 applications sent" || true
    exit 74
  fi
  TIME_LIMIT_NOTE="stopped after $(tl_words) — 0 applications sent"
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 71 "$TIME_LIMIT_NOTE" || true
  notify "apply run stopped: the time limit ($(tl_words)) was reached"
  exit 71
}

# --- LIVE-002 (2026-12-13): provider-failure retry ladder. When a worker run (or the
# step-0a probe) ended because the AI PROVIDER failed — the TL-059 429 burned all 3
# attempts of a query on a rate limit and the round still ended rc 0 — the wrapper
# waits and relaunches the SAME invocation. Classification is brains'
# `worker_provider_failure <trace_file>` (ONE line `<kind>\t<plain reason>` only when
# the run ENDED on a provider failure; kinds: rate_limit, overloaded, server_error,
# timeout, network, auth; `auth` is never retried — waiting cannot fix credentials).
# The ladder is the JOBAPPLY_PROVIDER_RETRY_WAITS knob (default "60 120 240"; test runs
# use e.g. "0 0 0"), at most 3 retries per round. Until brains' classifier lands in
# worker_lib.sh the guarded call degrades to today's no-retry behavior, never an error. ---
provider_failure_kind() {   # $1 = trace file -> prints "<kind>\t<reason>" or nothing (rc 0)
  type worker_provider_failure >/dev/null 2>&1 || return 0
  worker_provider_failure "$1" 2>/dev/null || return 0
}
provider_retry_wait() {     # $1 = retry number (1-based) -> prints the seconds to wait
  local w i=1 pick=""
  for w in ${JOBAPPLY_PROVIDER_RETRY_WAITS:-60 120 240}; do
    if [[ "$i" == "$1" ]]; then pick="$w"; fi
    [[ -z "$pick" ]] && pick="$w"   # fewer waits than retries: repeat the last one
    i=$(( i + 1 ))
  done
  [[ "$pick" =~ ^[0-9]+$ ]] || pick=0
  printf '%s' "$pick"
}

# --- BROWSER-001 helpers (2026-12-03): the browser is driven ONLY through the playwright
# browser tools — never a script (TL-006/TL-011 drove Chrome by bash/CDP). Four signals
# say the round's core assumption is broken, and the wrapper stops on each:
#   rc 67 — STEP 2b: brains' browser_selftest.py cannot drive the tool (before any worker);
#   rc 68 — after ANY worker attempt: the guard wrote a `BLOCKED browser-by-script` line
#           into $JOBAPPLY_BROWSER_REPORT, the worker wrote `RED FLAG: BROWSER_TOOL`, or
#           the worker wrote `RED FLAG: BROWSER_CLICK` (BROWSER-002, 2026-12-12: two
#           browser_click timeouts in a row — the page the tool drives is hidden).
# The shared run log lives in TWO places today (PATHS-001): the data-root copy below, and
# the engine-folder copy the workers still write (their launch prompt names it relative to
# their working directory). Every worker-written signal counts in EITHER copy. ---
browser_run_log_copies() {
  printf '%s\n' "$SHARED_RUN_LOG" "$DIR/output/$(basename "$SHARED_RUN_LOG")"
}

browser_stop_reason() {
  # rc 0 = stop the round; prints one human reason line. A lowercase `blocked` here on
  # purpose: the uppercase token BLOCKED belongs to rails' guard lines, which is what
  # the grep below matches.
  if [[ -f "$JOBAPPLY_BROWSER_REPORT" ]] && grep -q "BLOCKED" "$JOBAPPLY_BROWSER_REPORT" 2>/dev/null; then
    printf 'the guard blocked a browser-by-script attempt (see %s)\n' "$(basename "$JOBAPPLY_BROWSER_REPORT")"
    return 0
  fi
  local f
  while IFS= read -r f; do
    # BROWSER-002 (2026-12-12): the page was VISIBLE-working but two browser_click
    # timeouts fired in a row — the worker raised RED FLAG: BROWSER_CLICK and stopped.
    # Same treatment as a broken tool: the round ends, rc 68, report section.
    if [[ -f "$f" ]] && grep -q "RED FLAG: BROWSER_CLICK" "$f" 2>/dev/null; then
      printf 'the browser could not click on the page twice in a row — the round stopped (RED FLAG: BROWSER_CLICK in %s)\n' "$(basename "$f")"
      return 0
    fi
    if [[ -f "$f" ]] && grep -q "RED FLAG: BROWSER_TOOL" "$f" 2>/dev/null; then
      printf 'the worker reported the browser tool broken (RED FLAG: BROWSER_TOOL in %s)\n' "$(basename "$f")"
      return 0
    fi
  done < <(browser_run_log_copies)
  return 1
}

run_log_has_preflight_stop() {
  # TL-011: rc 0 when this round's shared run log (either PATHS-001 copy) carries a
  # DELIBERATE preflight stop — the routine's `PREFLIGHT STOP` marker (2026-12-03), or
  # the legacy `daily cap reached` stop wording an older rendered CLAUDE.md still uses.
  # Such a stop is final: the worker decided not to work; a CONTINUATION relaunch would
  # re-read the same cap and stop again.
  local f
  while IFS= read -r f; do
    [[ -f "$f" ]] || continue
    if grep -q "^PREFLIGHT STOP" "$f" 2>/dev/null || grep -q "daily cap reached" "$f" 2>/dev/null; then
      return 0
    fi
  done < <(browser_run_log_copies)
  return 1
}

append_round_stop_section() {
  # $1 = query number, $2 = attempt number, $3 = the attempt's trace summary
  # (trace_result.py summary). Says WHY the round stopped, in the report itself.
  local q="$1" a="$2" qsum="$3" observed
  {
    printf '\n## Round stopped %s\n\n' "$(date '+%H:%M:%S')"
    printf -- '- attempt: q%s.a%s\n' "$q" "$a"
    printf -- '- trace summary: %s\n' "${qsum:-(no summary in trace)}"
    observed="$LOG_DIR/observed_${TS}_q${q}_a${a}.log"
    if [[ -s "$observed" ]]; then
      printf -- '- live summary (last 15 lines of %s):\n' "$(basename "$observed")"
      tail -15 "$observed" | sed 's/^/  > /'
    fi
  } >> "$JOBAPPLY_BROWSER_REPORT"
}

# --- PORT-001 B1 (2026-12-13): reconcile leftover status='pending' rows. Live mode writes a
# pending row right before the final Submit click (CLAUDE.template.md step 4.7) and finalises
# it right after confirmation (step 4.8, the ONE UPDATE shape); a pending row survives past
# the round only when a worker crashed or hit the turn cap between those two steps. This
# wrapper step — never a worker, no guard hook binds here — settles every leftover from the
# run-log markers: finalise on a success signal, remove on a failure marker, keep YOUNG,
# report STALE past 6 h. It runs AFTER this round's STEP 0b DB backup and before db_report.sh
# so the mirror shows settled rows. A reconcile failure is NEVER silent: one plain line here
# + RECONCILE_NOTE becomes the round's health note (and degrades a healthy rc to 1). ---
RECONCILE_NOTE=""
reconcile_pending_step() {
  local label="$1" rlog="${2:-}" out rc line stale
  if [[ ! -f "$DATA_ROOT/applications.db" ]]; then
    echo "[$label] no applications.db — nothing to reconcile"
    return 0
  fi
  echo "[$label] reconcile pending rows"
  local args=(--apply --db "$DATA_ROOT/applications.db")
  # Both PATHS-001 copies count (the data-root log the prompt names, plus the defensive
  # engine-folder copy a stale rendered program could still write).
  if [[ -n "$rlog" ]]; then
    args+=(--run-log "$rlog" --run-log "$DIR/output/$(basename "$rlog")")
  fi
  out="$(python3 "$DIR/reconcile_pending.py" "${args[@]}")"; rc=$?
  printf '%s\n' "$out" | sed "s/^/[$label] /"
  line="$(printf '%s\n' "$out" | grep '^reconcile_pending:' | tail -1)"
  if (( rc != 0 )) || [[ -z "$line" ]]; then
    echo "[$label] WARNING: pending-row reconcile failed (rc=$rc) — leftover pending rows may need a manual check"
    RECONCILE_NOTE="pending-row reconcile failed (rc=$rc) — leftover pending rows may need a manual check"
    return 1
  fi
  stale="$(printf '%s' "$line" | sed -nE 's/.*, ([0-9]+) stale$/\1/p')"
  if [[ -n "$stale" ]] && (( stale > 0 )); then
    notify "apply run: $stale stale pending row(s) — see the run log"
  fi
  return 0
}

# --- RB-2 lock: mkdir-based (macOS has no flock); stale-pid aware. Guards against two
# apply runs overlapping (double-submit risk) — a manual run started while the 05:01
# launchd run is still going, for example. Deliberately its OWN lock domain
# (output/.apply.lock), separate from the sweep's output/.sweep.lock: this script calls
# into run_mail_sweep.sh below, and a shared lock would deadlock on itself. Acquired here,
# AFTER the caffeinate re-exec guard above, so the exec never drops a held lock. ---
LOCKDIR="$LOG_DIR/.apply.lock"
acquire_lock() {
  local lockdir="$1"
  if mkdir "$lockdir" 2>/dev/null; then
    echo $$ > "$lockdir/pid"
    return 0
  fi
  local pid
  pid=$(cat "$lockdir/pid" 2>/dev/null || echo "")
  if [[ -z "$pid" ]]; then
    sleep 1   # holder may be between mkdir and pid-write — re-read before calling it stale
    pid=$(cat "$lockdir/pid" 2>/dev/null || echo "")
  fi
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    return 1   # genuinely held by a live process
  fi
  rm -rf "$lockdir"   # stale (holder is dead) — clear and retake once
  if mkdir "$lockdir" 2>/dev/null; then
    echo $$ > "$lockdir/pid"
    return 0
  fi
  return 1
}

if ! acquire_lock "$LOCKDIR"; then
  HELD_PID=$(cat "$LOCKDIR/pid" 2>/dev/null || echo "?")
  echo "[lock] another apply run is live (pid $HELD_PID) — skipping this run"
  notify "apply run skipped: another run is live (pid $HELD_PID)"
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 0 "skipped: lock held" || true
  round_summary_step 0 "$TS" --log "$LOG" --code lock_held
  exit 0
fi
tl_stop_init "$LOCKDIR" "$TS"   # STOP-001: from here "Stop this run" reaches this round only
# MONITOR-001 (2026-12-16): one `round_finished` event to the owner's PostHog when the round
# ends, whatever the exit path (it reads the verdict health_update.py just wrote). Best effort:
# bounded by telemetry.py's own 8 s timeout, its output only lands in this round's log, and
# it can never change the exit code. `TELEMETRY: off` in run_config.txt = nothing sent.
round_telemetry() {
  local rc="$1"
  [[ -f "$DIR/telemetry.py" ]] || return 0
  python3 "$DIR/telemetry.py" round --log "$LOG" --ts "$TS" --rc "$rc" </dev/null >>"$LOG" 2>&1 || true
}
trap 'RC_EXIT=$?; round_summary_step "$RC_EXIT" "$TS" --log "$LOG" >>"$LOG" 2>&1; round_telemetry "$RC_EXIT"; rm -rf "$LOCKDIR"' EXIT

# STREAM-001: one readable live feed per round — wrapper lines, every worker step of
# every query/attempt (both trace dialects), the agent's run-log markers, a "still
# working" line every 30 s. `tail -f <data root>/output/live.log` follows the newest
# round. Telemetry only: it never stops or decides anything, and it ends by itself
# when this script exits (--parent-pid). The second --marker-log is where the agent
# writes the shared run log today (engine folder, PATHS-001); harmless when absent.
LIVE_PID=""
LIVE_LOG="$LOG_DIR/live_${TS}.log"
python3 "$DIR/live_feed.py" --out "$LIVE_LOG" --link "$LOG_DIR/live.log" \
  --trace-glob "$LOG_DIR/agent_${TS}_q*_a*.ndjson" --wrapper-log "$LOG" \
  --marker-log "$LOG_DIR/run_${TS}.log" --marker-log "$DIR/output/run_${TS}.log" \
  --parent-pid $$ </dev/null >/dev/null 2>&1 &
LIVE_PID=$!
# (Re)set the EXIT trap only now that LIVE_PID exists; lock removal exactly as before.
trap 'RC_EXIT=$?; round_summary_step "$RC_EXIT" "$TS" --log "$LOG" >>"$LOG" 2>&1; round_telemetry "$RC_EXIT"; kill "$LIVE_PID" 2>/dev/null; rm -rf "$LOCKDIR"' EXIT
echo "[feed] live feed: $(basename "$LIVE_LOG") — follow with: tail -f $LOG_DIR/live.log"

JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply start || true

# STEP 0u — CVUPLOAD-001: copy the CV(s) the profile names into <data>/output/uploads, the one
# folder the browser tool may upload from (prepare_uploads.py; it prints the plain lines). No CV
# ready = no round: rc 70, health note, notification, BEFORE any worker (and before the probe).
UPLOADS_OUT="$(python3 "$DIR/prepare_uploads.py" 2>&1)"; UPLOADS_RC=$?
printf '%s\n' "$UPLOADS_OUT"
if (( UPLOADS_RC != 0 )); then
  UPLOADS_WHY="$(printf '%s\n' "$UPLOADS_OUT" | sed -n '1s/^\[uploads\] STOPPED: //p')"
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 70 "stopped: your CV is not ready — ${UPLOADS_WHY:-prepare_uploads.py failed (rc=$UPLOADS_RC)}" || true
  notify "apply run STOPPED: your CV file is not ready (rc 70)"
  exit 70
fi

# STEP 0a — intelligence check (BRAIN-003): ONE real call to the chosen AI — worker_lib.sh
# probe, the same argv a round launches, under timeout|gtimeout when one exists — BEFORE
# mail, Chrome or LinkedIn. A round whose brain cannot answer stops here and says why;
# it must not die three times on LinkedIn and still end as "complete". The probe's own
# line (`[probe] … answered: …` / `[probe] FAILED (…): …`) goes to the run log verbatim.
# `bash …` because worker_lib.sh is tracked as mode 100644 (not executable).
# The same PATH STEP 3 gives the worker, so claude/pi/gtimeout resolve exactly as in a round.
# INSTALL-002 (2026-12-16): launchd's PATH is /usr/bin:/bin:/usr/sbin:/sbin — add the three places
# the tools land (uv: ~/.local/bin; Homebrew on Apple chips: /opt/homebrew/bin; the nodejs.org
# installer and Intel Homebrew: /usr/local/bin), the same list app/run_app.sh uses.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
# LIVE-002: the probe gets the same provider-retry ladder as the round's attempts — a
# 429 here stops the round before it starts (TL-059). The probe's full output is saved
# for brains' classifier (guarded call: until worker_provider_failure lands in
# worker_lib.sh, a failed probe behaves exactly as before — one try, rc 65).
PROBE_TRACE="$LOG_DIR/probe_failure_${TS}.log"
probe_step() { bash "$DIR/worker_lib.sh" probe >"$PROBE_FILE" 2>&1; }   # redirects live INSIDE the step, so tl_run's own lines reach the log
run_probe() {
  PROBE_FILE="$LOG_DIR/probe_out_${TS}.tmp"
  TL_STEP_LABEL=0a
  tl_run probe_step
  PROBE_RC=$?
  PROBE_OUT="$(cat "$PROBE_FILE" 2>/dev/null)"; rm -f "$PROBE_FILE"
  if (( TL_STOPPED )); then time_limit_exit_early; fi   # CAP-001 (b): a hung probe ends the round (rc 71)
  [[ -n "$PROBE_OUT" ]] && printf '%s\n' "$PROBE_OUT"
  printf '%s\n' "$PROBE_OUT" > "$PROBE_TRACE" 2>/dev/null || true
}
run_probe
PROBE_RETRIES=0
PROBE_KIND=""
while [[ "$PROBE_RC" -ne 0 ]]; do
  # <reason>: what follows `[probe] FAILED (<worker>/<model>): ` — or, for a refusal (rc 64,
  # nothing launched), the last stderr line that is not the keys-loaded note. A provider
  # classification (when brains' function is present) replaces it with the plain reason.
  PROBE_REASON="$(printf '%s\n' "$PROBE_OUT" | sed -n 's/^\[probe\] FAILED ([^)]*): //p' | tail -1)"
  [[ -n "$PROBE_REASON" ]] || PROBE_REASON="$(printf '%s\n' "$PROBE_OUT" | grep -v '^\[worker_lib\] keys loaded' | tail -1)"
  PFAIL="$(provider_failure_kind "$PROBE_TRACE")"
  PROBE_KIND=""
  [[ -n "$PFAIL" ]] && PROBE_KIND="${PFAIL%%$'\t'*}"
  [[ -n "$PFAIL" ]] && PROBE_REASON="${PFAIL#*$'\t'}"
  if [[ -z "$PROBE_KIND" || "$PROBE_KIND" == "auth" || "$PROBE_RETRIES" -ge 3 ]]; then
    break   # not a retryable provider failure (or `auth`), or the ladder is spent
  fi
  WAIT_N="$(provider_retry_wait "$(( PROBE_RETRIES + 1 ))")"
  echo "[0a] the AI provider did not answer (${PROBE_REASON:-$PROBE_KIND}) — waiting $WAIT_N s, retry $(( PROBE_RETRIES + 1 ))/3"
  tl_sleep "$WAIT_N"
  PROBE_RETRIES=$(( PROBE_RETRIES + 1 ))
  run_probe
done
if [[ "$PROBE_RC" -ne 0 ]]; then
  if [[ -n "$PROBE_KIND" && "$PROBE_KIND" != "auth" && "$PROBE_RETRIES" -ge 3 ]]; then
    echo "[0a] the AI provider did not answer after 3 retries (${PROBE_REASON:-$PROBE_KIND}) — not starting the round"
  else
    echo "[0a] FAILED — the AI cannot be reached; not starting the round"
  fi
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 65 "intelligence unreachable: ${PROBE_REASON:-probe failed}" || true
  notify "apply run stopped: the AI cannot be reached"
  exit 65
fi

# STEP 0 — nightly mail sweep, run before AND after the apply round (see STEP 4 below) so
# response mail filed overnight (or just now, mid-run) is reflected before/after applying.
# Product guard (2026-08-19): the Gmail reader is optional. Without its venv + a stored
# OAuth token the sweep can only fail (rc=127) and the step-4 agent only burns tokens
# hunting for a venv that isn't there (and its `find /` walks trip macOS folder-access
# prompts), so both mail steps are skipped outright until Gmail is actually set up.
MAIL_READY=0
if [[ -x "$DIR/inbox_reader/.venv/bin/python" && -f "$DIR/inbox_reader/token_modify.json" ]]; then
  MAIL_READY=1
fi
# MAILRUN-001: MAIL_STEPS in run_config.txt switches BOTH mail steps (0 and 4). Default OFF —
# only an exact `MAIL_STEPS: on` (any case) turns them on; a missing line, a missing file or
# any other value is off. Read fresh each round, the same way MODE and the caps are read.
# mail_steps_switch_begin
mail_steps_setting() {
  local raw
  raw=$(sed -n 's/^MAIL_STEPS:[[:space:]]*\([^[:space:]]*\).*/\1/p' "$DATA_ROOT/run_config.txt" 2>/dev/null | head -1 | tr 'A-Z' 'a-z')
  if [[ "$raw" == "on" ]]; then echo on; else echo off; fi
}
# mail_steps_switch_end
MAIL_STEPS=$(mail_steps_setting)
if [[ -n "${JOBAPPLY_SKIP_SWEEPS:-}" ]]; then
  echo "[0] pre-run mail sweep SKIPPED (JOBAPPLY_SKIP_SWEEPS set — test run)"
elif [[ "$MAIL_STEPS" != "on" ]]; then
  echo "[0] mail check skipped (switched off in the settings)"
elif [[ "$MAIL_READY" -ne 1 ]]; then
  echo "[0] pre-run mail sweep SKIPPED (Gmail reader not set up on this Mac)"
else
  echo "[0] pre-run mail sweep"
  TL_STEP_LABEL=0
  # MAILRUN-001 (2026-12-25): the same AI check as step 4. The rule-based sweep used to run
  # here and left the AI only the emails it could not sort.
  if ! tl_run "$DIR/run_mail_agent.sh" && (( ! TL_STOPPED )); then
    echo "[0] mail check failed — falling back to regex sweep"
    tl_run "$DIR/run_mail_sweep.sh" || true
  fi
  if (( TL_STOPPED )); then time_limit_mail_health; time_limit_exit_early; fi   # CAP-001 (b)
fi

# STEP 0b — periodic DB backup (2026-07-30): applications.db is weeks of irreplaceable
# outcome data. Take a .backup snapshot when the newest one is 3+ days old; keep the
# last 10 (~a month of history). *.db is gitignored, so backups never reach the repo.
BK_DIR="$DATA_ROOT/backups"; mkdir -p "$BK_DIR"   # MULTI-001: backups are per-user data → data root (default = $DIR/backups, unchanged unset)
NEWEST_BK=$(ls -t "$BK_DIR"/applications_*.db 2>/dev/null | head -1)
if [[ -z "$NEWEST_BK" || $(( $(date +%s) - $(stat -f %m "$NEWEST_BK") )) -ge $(( 3*86400 )) ]]; then
  if sqlite3 "$DATA_ROOT/applications.db" ".backup '$BK_DIR/applications_$(date +%Y%m%d).db'"; then
    echo "[0b] DB backup written: backups/applications_$(date +%Y%m%d).db"
    # portable CSV copies alongside the snapshot (freshened post-round by db_to_csv.sh)
    for f in "${JOBAPPLY_DATA:-$DIR/..}/applications.csv" "${JOBAPPLY_DATA:-$DIR/..}/application_events.csv"; do
      [[ -f "$f" ]] && cp "$f" "$BK_DIR/$(basename "${f%.csv}")_$(date +%Y%m%d).csv"
    done
    ls -t "$BK_DIR"/applications_*.db 2>/dev/null | tail -n +11 | xargs rm -f 2>/dev/null || true
    ls -t "$BK_DIR"/*_2*.csv 2>/dev/null | tail -n +21 | xargs rm -f 2>/dev/null || true
  else
    echo "[0b] WARN: DB backup FAILED — continuing the run"
  fi
else
  echo "[0b] DB backup fresh enough ($(basename "$NEWEST_BK"))"
fi

# STEP 1 — cold-open the logged-in Chrome (the everyday first step). PORT-001 (BRAIN-003
# Stage 3a): the launcher may walk UP from the configured port when another program holds
# it — it never drives a foreign browser. It reports the chosen port BOTH in
# output/cdp_port (deleted above, so the file can only be THIS run's report) and as the
# LAST stdout line `CDP_PORT=<n>`; per-conflict lines look like `CDP_PORT_IN_USE=<p>: <name>`.
echo "[1] launch_chrome.sh"
LC_OUT="$(bash "$DIR/launch_chrome.sh" 2>&1)"; LC_RC=$?
printf '%s\n' "$LC_OUT"
if (( LC_RC != 0 )); then
  echo "[1] FAILED — aborting scheduled run"
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 1 "launch_chrome.sh failed" || true
  notify "apply run FAILED: launch_chrome.sh"
  exit 1
fi
# PORT-001: the reported port (file first — it exists only when this run's launcher wrote
# it) replaces the configured one for STEP 2, STEP 3b and the worker export below.
REPORTED="$(cat "$DATA_ROOT/output/cdp_port" 2>/dev/null || true)"
if [[ "$REPORTED" =~ ^[0-9]+$ ]]; then
  PORT="$REPORTED"
fi
# Exactly ONE line per run saying which port the round drives and why it differs (or not)
# from the configured one. The holder of the CONFIGURED port = the first conflict line.
IN_USE="$(printf '%s\n' "$LC_OUT" | sed -n 's/^CDP_PORT_IN_USE=[0-9]*: //p' | head -1)"
if [[ -n "$IN_USE" ]]; then
  echo "[1] CDP port $PORT (configured $CONFIGURED_PORT: in use by $IN_USE)"
else
  echo "[1] CDP port $PORT (configured $CONFIGURED_PORT: reused)"
fi
# PORT-001: export the REPORTED port (STEP 1) right away, unconditionally — STEP 2b's
# self-test attaches to this same port, and the workers' .mcp.json / the pi guard
# extension (.pi/extensions/jobapply-guard.ts) expand it at worker start.
export JOBAPPLY_CDP_PORT="$PORT"

# STEP 2 — ACTIVELY verify login: open a /feed tab over CDP and see where it lands.
# A passive read of the first tab misfires when a stale Chrome has 0 tabs or the front tab
# isn't the feed — that exact false-negative skipped the 2026-06-09 run. So we open /feed
# ourselves, then pass only if a tab actually sits on /feed (fail on login/authwall/checkpoint).
echo "[2] verify CDP + login (active /feed probe)"
# BROWSER-002 (2026-12-12): the probe opens a SECOND tab. Capture the new tab's id from
# the /json/new reply and CLOSE that one tab after the state below is read — never a
# blind close of the user's other tabs; only the tab THIS probe created. Why: a leftover
# probe tab can become the browser tool's background 'current' tab at worker attach (the
# MCP server picks pages()[0] and Chrome's tab order is not stable), and every click on
# a hidden page times out (TL-016 root cause). Chrome ≥111 replies with the target JSON
# object; older builds reply with the plain id — both handled.
PROBE_TAB_ID="$(curl -s --max-time 8 -X PUT "http://127.0.0.1:${PORT}/json/new?https://www.linkedin.com/feed/" 2>/dev/null | python3 -c '
import json, sys
raw = sys.stdin.read().strip()
try:
    print(json.loads(raw).get("id", ""))
except Exception:
    print(raw if raw and len(raw) <= 64 else "")   # legacy reply: the id itself
' 2>/dev/null)" || PROBE_TAB_ID=""
if [[ -z "$PROBE_TAB_ID" ]]; then
  echo "[2] WARN: /json/new probe failed; reading existing tabs anyway"
fi
sleep 7   # let /feed render or redirect to login
STATE=$(curl -s --max-time 8 "http://127.0.0.1:${PORT}/json" | python3 -c "import sys,json
try: d=json.load(sys.stdin)
except Exception: print('UNREACHABLE'); raise SystemExit
urls=[(t.get('url') or '') for t in d if t.get('type')=='page']
feed=[u for u in urls if '/feed' in u]
out =[u for u in urls if any(x in u for x in ('login','authwall','uas/login','checkpoint'))]
if   feed: print('LOGGED_IN  '+feed[0])
elif out:  print('LOGGED_OUT '+out[0])
else:      print('LOGGED_OUT (no /feed tab; urls='+(','.join(urls) or 'none')+')')")
echo "[2] $STATE"
# BROWSER-002: the state is read — the probe tab has no further job. Close it by its own
# id so the round leaves ONE visible tab for the browser tool to drive.
if [[ -n "$PROBE_TAB_ID" ]]; then
  if curl -s --max-time 5 "http://127.0.0.1:${PORT}/json/close/${PROBE_TAB_ID}" >/dev/null 2>&1; then
    echo "[2] probe tab closed (BROWSER-002: one visible tab for the browser tool)"
  else
    echo "[2] WARN: could not close the probe tab (id ${PROBE_TAB_ID:0:8}…) — the browser tool's first tab may be hidden"
  fi
fi

# STEP 2b — browser tool self-test (BROWSER-001, 2026-12-03). Before the FIRST worker,
# prove — with ONE real playwright-MCP call chain against the SAME Chrome STEP 1 just
# opened/verified, no AI involved (brains' browser_selftest.py) — that the browser tools
# the routine must use actually work. TL-006/TL-011 workers drove Chrome with bash/CDP
# scripts; since BROWSER-001 the playwright tool is the ONLY driver, so a round whose
# tool is broken must never start: fail => rc 67, health note, and NO worker is launched.
# A missing python3 or a missing selftest script fails too — never a silent skip.
# Dev-only escape hatch: JOBAPPLY_SKIP_BROWSER_SELFTEST=1 prints a loud SKIPPED line
# (test runs only; NEVER set it on a user machine).
echo "[2b] browser tool self-test (port ${JOBAPPLY_CDP_PORT})"
SELFTEST_RC=0
ST_REASON=""
if [[ -n "${JOBAPPLY_SKIP_BROWSER_SELFTEST:-}" ]]; then
  echo "[2b] SKIPPED — JOBAPPLY_SKIP_BROWSER_SELFTEST=1 (dev/test only): ASSUMING the playwright browser tool works without proof. NEVER set this on a user machine."
elif [[ ! -f "$DIR/browser_selftest.py" ]]; then
  SELFTEST_RC=67
  ST_REASON="browser_selftest.py missing from the engine folder ($DIR)"
  echo "[2b] BROWSER_SELFTEST=fail reason=$ST_REASON"
elif ! command -v python3 >/dev/null 2>&1; then
  SELFTEST_RC=67
  ST_REASON="python3 not found on PATH"
  echo "[2b] BROWSER_SELFTEST=fail reason=$ST_REASON"
else
  ST_OUT="$(python3 "$DIR/browser_selftest.py" --port "$JOBAPPLY_CDP_PORT" --report "$JOBAPPLY_BROWSER_REPORT" 2>&1)"
  SELFTEST_RC=$?
  [[ -n "$ST_OUT" ]] && printf '%s\n' "$ST_OUT"
  ST_RESULT="$(printf '%s\n' "$ST_OUT" | grep '^BROWSER_SELFTEST=' | tail -1)"
  [[ -n "$ST_RESULT" ]] || ST_RESULT="(browser_selftest.py printed no BROWSER_SELFTEST line)"
  echo "[2b] $ST_RESULT"
  if (( SELFTEST_RC != 0 )); then
    ST_REASON="$(printf '%s\n' "$ST_RESULT" | sed -n 's/^BROWSER_SELFTEST=fail reason=//p')"
    [[ -n "$ST_REASON" ]] || ST_REASON="browser_selftest.py exited rc=$SELFTEST_RC without a fail line"
  fi
fi
if (( SELFTEST_RC != 0 )); then
  # No self-test section in the report yet (the script writes it on its own paths —
  # a missing script/python3 never ran): leave the small report a STOPPED round owes.
  [[ -f "$JOBAPPLY_BROWSER_REPORT" ]] || printf '# Browser tool report — %s\n\n- %s SELFTEST FAIL: %s\n' \
    "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$(date '+%H:%M:%S')" "$ST_REASON" > "$JOBAPPLY_BROWSER_REPORT"
  echo "[browser] STOPPED before LinkedIn work: the Playwright tool does not work — report: $JOBAPPLY_BROWSER_REPORT"
  JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply 67 "browser tool self-test failed: $ST_REASON" || true
  notify "apply run STOPPED: the Playwright browser tool does not work (rc 67)"
  exit 67
fi

# STEP 3 — run the apply routine headless. The routine self-gates on MODE / daily cap
# (read fresh from run_config.txt); no run window — the launchd schedule time is the only 'when'. Needs
# /opt/homebrew/bin on PATH so the worker (claude or pi, dispatched by worker_lib.sh) can
# spawn the npx (playwright) + uvx (sqlite) MCP servers, and ~/.local/bin for the claude
# binary (native installer); a non-interactive -p run skips permission prompts
# (--dangerously-skip-permissions on the claude branch, --approve on the pi branch).
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
# Foreground-Bash timeout backstop: the harness does NOT block past a foreground command's
# timeout (default 120s) — it moves the still-running command to the BACKGROUND, which
# strands the agent mid-gap and its "waiting..." message then terminates the -p run (that is
# how the 2026-07-22 run died at 1 card / 0 applies on a >120s APPLY_GAP sleep). Raise the
# default so the 90-240s gap sleeps always block in the foreground.
export BASH_DEFAULT_TIMEOUT_MS=300000
# Guard hook (2026-07-30): arm guard_hook.py (wired in ../.claude/settings.json for the
# claude worker, loaded via .pi/extensions/jobapply-guard.ts for the pi worker) for every
# worker this wrapper launches (incl. the step-4 mail agent, which inherits the env) —
# workers may not edit config/code or mutate the DB beyond SELECT + plain INSERT; denied
# attempts surface as ISSUE: lines in the run log instead.
export JOBAPPLY_GUARD=1
# DBTOOL-001 (2026-12-13): rails' role marker — every worker launched here is an 'apply'
# session; the guard scopes its worker denies by it (record.py, the ONLY writer of
# applications, is allowed for this role; every other write stays denied, reads stay free).
export JOBAPPLY_ROLE=apply
# MULTI-002b: .mcp.json's playwright args expand ${JOBAPPLY_CDP_PORT:-9222} and
# ${JOBAPPLY_DATA:-.}/output from the worker's environment — make sure both are exported
# for the worker invocations below (JOBAPPLY_DATA only when actually set: exporting an
# empty default here would push "user mode" into the child scripts, e.g. bind_user.sh).
# BROWSER-001: JOBAPPLY_CDP_PORT (the REPORTED port) is already exported above STEP 2b,
# which attached its self-test to exactly this value.
if [[ -n "${JOBAPPLY_DATA:-}" ]]; then export JOBAPPLY_DATA; fi
RC=0
SUMMARY=""
BROWSER_STOP_NOTE=""   # BROWSER-001: set when a browser-tool stop ends the round (rc 68)
PROVIDER_STOP_NOTE=""  # LIVE-002: set when a provider death ends the round after 3 retries (rc 69)
ROUND_BROKEN=0         # BROWSER-001: a browser-tool stop breaks BOTH loops (no relaunch, no further queries)
PROVIDER_GIVEUP=0      # LIVE-002: a provider death after 3 spent retries (or `auth`) breaks BOTH loops
PROVIDER_RETRIES=0     # LIVE-002: retries spent this ROUND (round-scoped, never reset per query/attempt)
if [[ "$STATE" == LOGGED_IN* ]]; then
  # --- P1 context resets: ONE worker INVOCATION PER SEARCH QUERY -----------------
  # A single all-day session re-reads its whole growing history every turn — ~90% of the
  # 2026-07-22 run's $98 was cache-reads by turn 663. Per-query invocations restart from
  # a small fresh context instead. All real state already lives OUTSIDE the context:
  # dedup in applications.db, switches in run_config.txt, Chrome keeps its tabs between
  # invocations, and this round's evaluations accumulate in ONE shared run log every
  # invocation reads first and appends to. A crash now costs one query, not the day.
  # Wrapper-side switches (the routine still re-reads run_config.txt fresh itself —
  # these copies are only for the loop's cap arithmetic):
  MODE=$(sed -n 's/^MODE:[[:space:]]*\([a-z]*\).*/\1/p' "$DATA_ROOT/run_config.txt" | head -1)
  DAILY_CAP=$(sed -n 's/^DAILY_APPLY_CAP:[[:space:]]*\([0-9]*\).*/\1/p' "$DATA_ROOT/run_config.txt" | head -1)
  MAX_PER_RUN=$(sed -n 's/^MAX_APPLIES_PER_RUN:[[:space:]]*\([0-9]*\).*/\1/p' "$DATA_ROOT/run_config.txt" | head -1)
  MAX_PER_RUN="${JOBAPPLY_MAX_APPLIES:-$MAX_PER_RUN}"   # test knob: cap applies for a one-off test run
  SHARED_RUN_LOG="$LOG_DIR/run_${TS}.log"
  # LIVE-001 shared contract: export the posting-languages gate for every worker this
  # round — comma-separated ISO codes from profile.yaml job_search.posting_languages,
  # parsed by job_language.py's own tested reader (--print-allowed, stdlib-only) under
  # refresh_program.sh's interpreter preference (the app venv python first — PyYAML is
  # pinned there — else python3 on PATH). EMPTY = the language gate is off (the worker
  # never runs the helper; today's behavior byte-for-byte).
  LANG_PY="$DIR/../app/.venv/bin/python3"
  [[ -x "$LANG_PY" ]] || LANG_PY="$(command -v python3 || true)"
  JOBAPPLY_POSTING_LANGUAGES=""
  if [[ -n "$LANG_PY" ]]; then
    JOBAPPLY_POSTING_LANGUAGES="$($LANG_PY "$DIR/job_language.py" --print-allowed --profile "$DATA_ROOT/profile.yaml" 2>/dev/null)" || true
  fi
  export JOBAPPLY_POSTING_LANGUAGES
  # PORT-001 (2026-12-13, TL-057): the query plan replaces the old 1..9 sweep. query_plan.py
  # reads this user's profile.yaml job_search.search_queries — stable numbers: a disabled
  # entry KEEPS its number — plus job_search.posting_languages through job_language.py's own
  # reader (LANG-001; stdlib-only, plain python3 — no PyYAML anywhere), and prints one line
  # per entry: N<TAB>enabled|disabled|lang-off<TAB>max_pages-or-0<TAB>lang. Only enabled (and
  # not lang-off) numbers reach the loop below, each with one plain skip line for the rest.
  # FAIL SAFE (TL-057 ran two switched-off queries because nothing here read the flag; the
  # original fell back to 1..9, which widens the sweep on a broken profile — never again):
  # any query_plan.py failure runs NOTHING this round. An empty plan (every search switched
  # off) is a quiet, successful round — a plain line, no workers, rc 0.
  QUERY_PLAN_ERR="$LOG_DIR/query_plan_${TS}.err"
  QUERY_PLAN_OUT=$(python3 "$DIR/query_plan.py" --profile "$DATA_ROOT/profile.yaml" 2>"$QUERY_PLAN_ERR")
  QUERY_PLAN_RC=$?
  QUERY_PLAN_FAILED=0
  QUERY_NUMS=""
  QUERY_COUNT=0
  if (( QUERY_PLAN_RC != 0 )); then
    QUERY_PLAN_FAILED=1
    QUERY_PLAN_OUT=""
    echo "[3] QUERY PLAN FAILED (query_plan.py rc=$QUERY_PLAN_RC) — running nothing this round; details: $(basename "$QUERY_PLAN_ERR")"
    sed -n '1,5p' "$QUERY_PLAN_ERR" | sed 's/^/[3]   plan: /'
  else
    while IFS=$'\t' read -r QN QSTATUS QPAGES QLANG; do
      [[ "$QN" =~ ^[0-9]+$ ]] || continue   # never launch a query named after a malformed plan line
      case "$QSTATUS" in
        enabled)  QUERY_NUMS="$QUERY_NUMS $QN" ;;
        disabled) echo "[3] query #$QN skipped (switched off)" ;;
        lang-off) echo "[3] query #$QN skipped (language $QLANG not in your job languages)" ;;
      esac
    done <<< "$QUERY_PLAN_OUT"
    # JOBAPPLY_QUERY_COUNT (test knob, tower rehearsals): TRUNCATES the launch list to its
    # first N numbers — it caps how many searches run, it does NOT renumber them (profile
    # query #4 is still query #4). Unset runs the full switched-on list. A non-numeric value
    # is ignored with a line rather than guessed at; 0 means zero queries.
    if [[ -n "${JOBAPPLY_QUERY_COUNT:-}" ]]; then
      if [[ "$JOBAPPLY_QUERY_COUNT" =~ ^[0-9]+$ ]]; then
        if (( JOBAPPLY_QUERY_COUNT == 0 )); then
          QUERY_NUMS=""
        else
          QUERY_NUMS=$(printf '%s\n' $QUERY_NUMS | sed -n "1,${JOBAPPLY_QUERY_COUNT}p")
        fi
      else
        echo "[3] JOBAPPLY_QUERY_COUNT='$JOBAPPLY_QUERY_COUNT' is not a number — ignoring it"
      fi
    fi
    QUERY_NUMS="${QUERY_NUMS# }"
    QUERY_COUNT=$(wc -w <<< "$QUERY_NUMS" | tr -d ' ')
    if (( QUERY_COUNT == 0 )); then
      echo "[3] no searches switched on — nothing to search this round"
    else
      # RESULT-001: written before the first search, so a round that starts none still says
      # how many it owed (round_summary.py reads this line).
      echo "[3] plan: $QUERY_COUNT searches"
    fi
  fi
  # Today's usage (since midnight on this Mac, CAP-002), the same rule as db_rules.py and the
  # routine's own cap query (prepare counts prepared).
  # PORT-001 B1: a live submit writes its row as 'pending' BEFORE the final Submit click and
  # only becomes 'applied' after confirmation — an unsettled pending row is an application
  # already in flight (it has no applied_at yet, so it counts by status_updated_at); without
  # it a crashed worker could push the round past the daily cap or the round budget.
  count_used() {
    if [[ "$MODE" == "prepare" ]]; then
      sqlite3 "$DATA_ROOT/applications.db" "SELECT COUNT(*) FROM applications WHERE status='prepared' AND status_updated_at >= datetime('now','localtime','start of day','utc');"
    else
      sqlite3 "$DATA_ROOT/applications.db" "SELECT COUNT(*) FROM applications WHERE (status='applied' AND applied_at >= datetime('now','localtime','start of day','utc')) OR (status='pending' AND status_updated_at >= datetime('now','localtime','start of day','utc'));"
    fi
  }
  cd "$DIR" || { echo "[3] cannot cd to $DIR — aborting"; exit 1; }
  # LIVE-001 (TL-055 defect 2, owner pick Proposal-1): MAX_APPLIES_PER_RUN caps the WHOLE
  # ROUND — every query and every attempt — not one worker invocation (a relaunch under
  # the old per-invocation cap was free to apply again: TL-055). So the round budget
  # DEFAULTS to MAX_PER_RUN; the JOBAPPLY_ROUND_BUDGET test knob still wins when it is
  # SMALLER (tower rehearsals share the DB with production — the old knob semantics).
  ROUND_BUDGET="$MAX_PER_RUN"
  if [[ -n "${JOBAPPLY_ROUND_BUDGET:-}" ]] && (( JOBAPPLY_ROUND_BUDGET < ROUND_BUDGET )); then
    ROUND_BUDGET="$JOBAPPLY_ROUND_BUDGET"
  fi
  USED0=$(count_used 2>/dev/null || echo 0)
  # CAP-001: hand the round to record.py (it refuses pending/prepared beyond these, inside
  # one launch). Start stamp = rows CREATED since now count; an empty budget exports 0.
  export JOBAPPLY_ROUND_LIMIT="${ROUND_BUDGET:-0}" JOBAPPLY_ROUND_START="$(date -u '+%Y-%m-%d %H:%M:%S')"
  ROUND_DONE=0
  QUERY_IDX=0
  # ANY-USER-001: Prepare mode's Submit block writes one line per stopped attempt.
  SUBMIT_BLOCKED_LOG="$LOG_DIR/submit_blocked.log"
  SUBMIT_BLOCKED0=$(cat "$SUBMIT_BLOCKED_LOG" 2>/dev/null | wc -l | tr -d ' ')
  for Q in $QUERY_NUMS; do
    QUERY_IDX=$(( QUERY_IDX + 1 ))
    # Red-flag stop: a CAPTCHA/verify/unusual-activity halt written by ANY invocation
    # stops the WHOLE round — do not keep hammering LinkedIn with the later queries.
    if [[ -f "$SHARED_RUN_LOG" ]] && grep -q "^RED FLAG" "$SHARED_RUN_LOG"; then
      echo "[3] RED FLAG found in $(basename "$SHARED_RUN_LOG") — stopping the round before query #$Q"
      notify "apply run STOPPED on red flag — check the run log"
      RC=1
      break
    fi
    USED=$(count_used 2>/dev/null || echo 0)
    if (( USED >= DAILY_CAP )); then
      echo "[3] daily cap reached ($USED/$DAILY_CAP) — stopping before query #$Q"
      break
    fi
    # --- Whale mitigation: hard turn cap per invocation + continuation attempts. -------
    # The 2026-07-23 benchmark put 66% of round cost in two 290+-turn invocations (the
    # discovery query and the week-wide backfill) — context snowballs WITHIN a big query
    # exactly like it used to across the whole day. So: cap every invocation at 150
    # turns, and when one ends without writing its "QUERY #N COMPLETE" marker to the
    # shared log (turn-capped or crashed), relaunch the SAME query as a CONTINUATION —
    # a fresh context that reads the log's "QUERY #N PAGE P DONE" markers and resumes
    # at the first unfinished page. Up to 3 attempts per query.
    ATTEMPT=1
    PROVIDER_RELUNCH=0   # LIVE-002: the next launch of THIS attempt is a provider-retry continuation
    while :; do
      TL_STEP_LABEL=3
      if tl_gate; then   # CAP-001 (b): the round time limit — launch nothing more
        RC="$(tl_rc)"
        ROUND_BROKEN=1
        break
      fi
      USED=$(count_used 2>/dev/null || echo 0)
      if (( USED >= DAILY_CAP )); then
        echo "[3] daily cap reached ($USED/$DAILY_CAP) — ending query #$Q attempts"
        ROUND_DONE=1
        break
      fi
      if (( USED - USED0 >= ROUND_BUDGET )); then
        echo "[3] round limit reached ($(( USED - USED0 ))/$ROUND_BUDGET applications this round) — ending the round"
        ROUND_DONE=1
        break
      fi
      SLOTS=$(( DAILY_CAP - USED ))
      (( SLOTS > MAX_PER_RUN )) && SLOTS=$MAX_PER_RUN
      REMAIN_ROUND=$(( ROUND_BUDGET - (USED - USED0) ))
      (( SLOTS > REMAIN_ROUND )) && SLOTS=$REMAIN_ROUND
      NDJSON="$LOG_DIR/agent_${TS}_q${Q}_a${ATTEMPT}.ndjson"
      # PORT-001 page cap: only when the plan gave this query a nonzero max_pages — appended
      # after the shared-log clause, nothing else in the prompt changes. The COMPLETE wrap-up
      # is spelled out: a page-capped query is EXHAUSTED, not cut off, so it must still write
      # QUERY #N COMPLETE or the wrapper relaunches it as a continuation that caps again.
      Q_MAX_PAGES=""
      [[ -n "$QUERY_PLAN_OUT" ]] && Q_MAX_PAGES=$(printf '%s\n' "$QUERY_PLAN_OUT" | awk -v q="$Q" '{split($0,f,"\\t"); if (f[1]==q && f[3]!="0") print f[3]}')
      BASE_PROMPT="SINGLE-QUERY MODE (see the 'Single-query mode' section of CLAUDE.md). This unattended invocation covers ONLY search query #$Q from profile.yaml job_search.search_queries — never any other query. Apply at most $SLOTS times in this invocation (the daily cap is folded into that number, but still run the per-apply DB cap check as the routine requires). Today's shared run log is $SHARED_RUN_LOG — an ABSOLUTE path: read it in preflight and skip on sight anything an earlier invocation already evaluated, then APPEND your own entries to it EXACTLY there (never a relative output/… copy; PATHS-001). Read $RUN_CONFIG_PROMPT fresh and obey MODE. Briefly narrate each decision as you go. Do NOT run db_report.sh (the wrapper runs it once after all queries)."
      BASE_PROMPT="$BASE_PROMPT CVs are uploaded ONLY from $DATA_ROOT/output/uploads/<exact CV file name> (an ABSOLUTE path; the wrapper put them there)."
      if [[ -n "$Q_MAX_PAGES" ]]; then
        BASE_PROMPT="$BASE_PROMPT This query has a page cap of $Q_MAX_PAGES result pages: after that many pages, log 'QUERY #$Q PAGE CAP' and end the invocation as if the query were exhausted — the normal QUERY #$Q COMPLETE wrap-up still binds."
      fi
      if (( ATTEMPT == 1 && PROVIDER_RELUNCH == 0 )); then
        PROMPT="$BASE_PROMPT"
      else
        PROMPT="$BASE_PROMPT CONTINUATION (attempt $ATTEMPT): a previous invocation of query #$Q was cut off mid-query (turn cap or error). Read the shared run log FIRST: results pages marked 'QUERY #$Q PAGE <P> DONE' are finished — re-open the query's filtered search URL (CLAUDE.md step 3), paginate directly to the first page of query #$Q WITHOUT a DONE marker, and continue from there. Do not re-evaluate anything already in the log."
      fi
      echo "[3] query #$Q ($QUERY_IDX/$QUERY_COUNT) attempt $ATTEMPT (cap $USED/$DAILY_CAP used; up to $SLOTS) — trace=$(basename "$NDJSON")"
      # BRAIN-001a: the worker (claude|pi per run_config.txt) is launched by worker_lib.sh,
      # which also exports JOBAPPLY_WORKER/JOBAPPLY_WORKER_MODEL for the DB stamping. Its
      # rc=64 means "launch refused" (unknown WORKER / pi without WORKER_MODEL) — the
      # reason is on stderr, which the tee above puts in this log.
      # The worker now runs in a background step: load the user's keys in THIS shell as well
      # (as the foreground launch always did) so worker_provider_failure can scrub key values
      # out of the reasons it prints.
      _load_user_keys 2>/dev/null || true
      worker_step() { invoke_worker "$PROMPT" 250 </dev/null >"$NDJSON"; }   # the redirects live INSIDE the step, so tl_run's own lines reach the log
      tl_run worker_step
      QRC=$?
      echo "[3] query #$Q attempt $ATTEMPT worker exited rc=$QRC"
      # NOTE: an attempt's rc is deliberately NOT folded into the round's RC here. A
      # turn-capped attempt exits rc=1 (error_max_turns) by design and its continuation
      # usually finishes the query — the query's real verdict is the COMPLETE-marker
      # check after this loop. Folding rc=1 in here made healthy rounds notify as
      # failures (2026-07-24 benchmark: 3/3 applies, rc=1 from two expected turn-caps).
      if [[ -s "$NDJSON" ]]; then
        # STREAM-001: read both worker dialects (claude stream-json AND pi --mode json)
        # through the shared trace reader — a pi trace has no "type":"result" event.
        QSUM=$(python3 "$DIR/trace_result.py" summary "$NDJSON")
        QCOST=$(python3 "$DIR/trace_result.py" cost "$NDJSON")
        echo "[q$Q.a$ATTEMPT \$${QCOST}] $QSUM"
        SUMMARY="${SUMMARY}[q$Q.a$ATTEMPT] ${QSUM} "
        PY="$DIR/.venv-obs/bin/python"
        [[ -x "$PY" ]] && "$PY" "$DIR/format_trace.py" < "$NDJSON" > "$LOG_DIR/observed_${TS}_q${Q}_a${ATTEMPT}.log" 2>&1
      fi
      # CAP-001 (b): the time limit stopped this worker (tl_run already printed the line and
      # stopped the AI and everything it started). Its trace summary above still counts;
      # the round ends here — no continuation, no further query — and STEP 3c/3b still run.
      if (( TL_STOPPED )); then
        RC="$(tl_rc)"
        ROUND_BROKEN=1
        break
      fi
      # BROWSER-001/002, after EVERY attempt: a `BLOCKED browser-by-script` line the
      # guard wrote into this round's browser report, the worker's
      # `RED FLAG: BROWSER_TOOL` (tool broken), or the worker's `RED FLAG:
      # BROWSER_CLICK` (two click timeouts in a row on a hidden/unreachable page) means
      # this attempt did NOT drive the browser cleanly through the playwright tools.
      # Stop EVERYTHING — no continuation of this query, no further queries, no
      # relaunch (rc 68) — and say WHY in the report.
      if BROWSER_REASON="$(browser_stop_reason)"; then
        if [[ "$BROWSER_REASON" == "the browser could not click"* ]]; then
          echo "[browser] STOPPED: the browser could not click on the page twice in a row — the round stopped — report: $JOBAPPLY_BROWSER_REPORT"
          BROWSER_STOP_NOTE="stopped: clicks failed twice in a row (RED FLAG: BROWSER_CLICK) — see $(basename "$JOBAPPLY_BROWSER_REPORT")"
        else
          echo "[browser] STOPPED: the worker did not use the browser tool — $BROWSER_REASON — report: $JOBAPPLY_BROWSER_REPORT"
          BROWSER_STOP_NOTE="stopped: the worker did not use the browser tool — see $(basename "$JOBAPPLY_BROWSER_REPORT")"
        fi
        append_round_stop_section "$Q" "$ATTEMPT" "$QSUM"
        RC=68
        ROUND_BROKEN=1
        break
      fi
      # Done with this query? The agent's wrap-up writes an explicit greppable marker.
      if [[ -f "$SHARED_RUN_LOG" ]] && grep -q "QUERY #$Q COMPLETE" "$SHARED_RUN_LOG"; then
        break
      fi
      # A red flag ends the attempts too (the outer loop's check then ends the round).
      if [[ -f "$SHARED_RUN_LOG" ]] && grep -q "^RED FLAG" "$SHARED_RUN_LOG"; then
        break
      fi
      # TL-011 (2026-12-03): a DELIBERATE preflight stop is final — not a cut-off. The
      # routine appends a line starting with exactly `PREFLIGHT STOP` to the shared run
      # log when a preflight condition ends the invocation before any work (today: the
      # daily cap already reached — the worker's fresh DB count can disagree with this
      # loop's count_used). Relaunching that query as a CONTINUATION re-reads the same
      # cap and stops again — the TL-011 test saw 3 workers for one "no". Rule: ANY
      # `PREFLIGHT STOP` line (either PATHS-001 copy) makes the CURRENT query's missing
      # COMPLETE marker final; the NEXT query still launches once and stops itself
      # without a relaunch, the same way.
      if run_log_has_preflight_stop; then
        echo "[3] query #$Q attempt $ATTEMPT stopped itself in preflight (PREFLIGHT STOP in the run log) — treating the query as finished, not relaunching"
        break
      fi
      # LIVE-002 (2026-12-13): recognise a provider death and retry WITHOUT spending an
      # attempt (the TL-059 429: all 3 attempts of query 1 ended early on one rate
      # limit and the round still said rc 0). brains' worker_provider_failure reads the
      # trace and prints ONE line `<kind>\t<reason>` only when the run ENDED on a
      # provider failure (guarded call — until it lands in worker_lib.sh this block is
      # inert and the loop behaves exactly as before). `auth` is never retried; a
      # retryable kind waits (JOBAPPLY_PROVIDER_RETRY_WAITS, default 60/120/240 s) and
      # relaunches the SAME attempt as a CONTINUATION — the 3-attempts budget and its
      # counter are untouched. After 3 spent retries (round-scoped) the round ends rc 69
      # with the reason in the health note; STEP 3c reconcile + STEP 3b still run.
      PFAIL=""
      [[ -s "$NDJSON" ]] && PFAIL="$(provider_failure_kind "$NDJSON")"
      if [[ -n "$PFAIL" ]]; then
        PKIND="${PFAIL%%$'\t'*}"
        PREASON="${PFAIL#*$'\t'}"
        if [[ "$PKIND" == "auth" || "$PROVIDER_RETRIES" -ge 3 ]]; then
          if [[ "$PKIND" == "auth" ]]; then
            echo "[3] the AI provider refused the credentials (${PREASON:-auth}) — ending the round (auth is not retried)"
            PROVIDER_STOP_NOTE="stopped: the AI provider refused the credentials (${PREASON:-auth}) — auth is not retried"
          else
            echo "[3] the AI provider did not answer after 3 retries (${PREASON:-$PKIND}) — ending the round"
            PROVIDER_STOP_NOTE="stopped: the AI provider did not answer after 3 retries (${PREASON:-$PKIND})"
          fi
          RC=69
          PROVIDER_GIVEUP=1
          break
        fi
        WAIT_N="$(provider_retry_wait "$(( PROVIDER_RETRIES + 1 ))")"
        echo "[3] the AI provider did not answer (${PREASON:-$PKIND}) — waiting $WAIT_N s, retry $(( PROVIDER_RETRIES + 1 ))/3"
        tl_sleep "$WAIT_N"
        PROVIDER_RETRIES=$(( PROVIDER_RETRIES + 1 ))
        PROVIDER_RELUNCH=1
        continue   # relaunch the SAME attempt (ATTEMPT unchanged) as a CONTINUATION
      fi
      if (( ATTEMPT >= 3 )); then
        echo "[3] query #$Q still incomplete after $ATTEMPT attempts — moving on"
        break
      fi
      ATTEMPT=$(( ATTEMPT + 1 ))
      PROVIDER_RELUNCH=0
    done
    if (( ROUND_BROKEN )); then
      break   # BROWSER-001 browser-tool stop — no further queries, no verdict re-write
    fi
    if (( PROVIDER_GIVEUP )); then
      break   # LIVE-002 provider death after 3 spent retries (or `auth`) — no further queries
    fi
    if (( ROUND_DONE )); then
      break   # cap or round budget reached mid-query — a successful end, no marker needed
    fi
    # The query's verdict: COMPLETE marker written -> success regardless of how many
    # attempts were turn-capped along the way. No marker after all attempts -> the query
    # genuinely failed (crash loop, unrecoverable error, red flag) -> degrade the round.
    if [[ ! -f "$SHARED_RUN_LOG" ]] || ! grep -q "QUERY #$Q COMPLETE" "$SHARED_RUN_LOG"; then
      echo "[3] query #$Q ended without a COMPLETE marker after $ATTEMPT attempt(s) (last rc=$QRC) — flagging the round"
      RC=1
    fi
  done
  if (( QUERY_PLAN_FAILED )); then
    # PORT-001 fail-safe: a round that could not read its plan searched NOTHING — say so in
    # the health note (Home reads apply.last_rc + note) and let the notification fire.
    RC=1
    SUMMARY="query plan failed — nothing searched this round "
    BROWSER_STOP_NOTE="query plan failed — no queries launched (see the round log)"
  fi
  # PORT-001 B1 STEP 3c: settle leftover pending rows on EVERY round end — the normal end,
  # the round/daily-cap stops, a red flag, the browser-tool stop (rc 68) and a query-plan
  # failure all converge here, so one call covers them all. The app's Run-now rehearsal and
  # any other caller go through THIS same wrapper, so app-started rounds are covered too.
  reconcile_pending_step "3c" "${SHARED_RUN_LOG:-}"
  # Refresh the human-readable DB mirror ONCE for the whole round (the single-query
  # invocations are told to skip it — saves a turn per query), plus the portable CSV
  # exports (applications.csv + application_events.csv — repo root, or $JOBAPPLY_DATA when set).
  ./db_report.sh >/dev/null 2>&1 || true
  ./db_to_csv.sh --no-open >/dev/null 2>&1 || true
  if [[ -s "$SUBMIT_BLOCKED_LOG" ]]; then
    SUBMIT_BLOCKED=$(( $(wc -l < "$SUBMIT_BLOCKED_LOG" | tr -d ' ') - ${SUBMIT_BLOCKED0:-0} ))
    (( SUBMIT_BLOCKED > 0 )) && echo "[3] Prepare mode stopped $SUBMIT_BLOCKED attempt(s) to press Submit — nothing was sent (submit_blocked.log)"
  fi
  echo "[3] round complete — shared run log: $(basename "$SHARED_RUN_LOG")"

  # STEP 3b — orphan-apply check + stray-tab cleanup (Proposal-1, added 2026-08-01).
  # A turn-capped worker dies silently. If it died MID-FORM, its 'APPLY START' marker has no
  # matching 'APPLY END': that application is NOT in the DB and may sit half-filled in a
  # browser tab — surface it loudly for human review. Then close every leftover tab over CDP
  # (workers keep tabs between invocations by design; post-round they are dead weight), keeping
  # one /feed tab so Chrome stays up and logged in. Deterministic — no worker invocation.
  echo "[3b] orphan-apply check + stray-tab cleanup"
  if [[ -f "$SHARED_RUN_LOG" ]]; then
    ORPHANS=$(python3 - "$SHARED_RUN_LOG" <<'PYEOF'
import re, sys
starts, ends = {}, set()
for line in open(sys.argv[1], errors="replace"):
    m = re.search(r'APPLY START:\s*job_id=(\S+?)\s*\|\s*(.*)', line)
    if m: starts[m.group(1)] = m.group(2).strip()
    m = re.search(r'APPLY END:\s*job_id=(\S+)', line)
    if m: ends.add(m.group(1))
for jid, rest in starts.items():
    if jid not in ends:
        print(f"job_id={jid} | {rest}")
PYEOF
)
    if [[ -n "$ORPHANS" ]]; then
      echo "[3b] ORPHANED APPLY — started but never finished; NOT in the DB, check by hand:"
      printf '%s\n' "$ORPHANS" | sed 's/^/[3b]   /'
      while IFS= read -r OLINE; do
        echo "ORPHAN APPLY: $OLINE" >> "$SHARED_RUN_LOG"
      done <<< "$ORPHANS"
      notify "apply run: orphaned application(s) need a manual check — see the run log"
    else
      echo "[3b] no orphaned applies (every APPLY START has an APPLY END)"
    fi
  fi
  CLOSE_IDS=$(curl -s --max-time 8 "http://127.0.0.1:${PORT}/json" | python3 -c '
import json, sys
try:
    targets = json.load(sys.stdin)
except Exception:
    sys.exit(0)   # CDP unreachable — nothing to clean
pages = [t for t in targets if t.get("type") == "page"]
keep = next((t["id"] for t in pages if "linkedin.com/feed" in (t.get("url") or "")), None)
if keep is None and pages:
    keep = pages[0]["id"]   # never close the last tab — Chrome would quit and drop the session
for t in pages:
    if t["id"] != keep:
        print(t["id"])')
  TABS_CLOSED=0
  for TID in $CLOSE_IDS; do
    curl -s --max-time 5 "http://127.0.0.1:${PORT}/json/close/$TID" >/dev/null 2>&1 && TABS_CLOSED=$((TABS_CLOSED+1))
  done
  echo "[3b] stray tabs closed: ${TABS_CLOSED}"
else
  echo "[3] SKIPPED routine — browser not logged in ($STATE)"
  SUMMARY="skipped: browser not logged in ($STATE)"
  # ANY-USER-001 C5: a signed-out LinkedIn is not a healthy night — rc 72, health not OK.
  if [[ "$STATE" == LOGGED_OUT* ]]; then
    RC=72
    SUMMARY="signed out of LinkedIn — sign in under Connections, then press Run now"
  else
    # The browser itself did not answer: nothing ran, so this night is not healthy either.
    RC=67
    SUMMARY="the browser could not be reached — nothing ran"
  fi
  # PORT-001 B1: no worker ran this round, but a previous hard-crashed round may still have
  # left a pending row — settle by age/application_events (no run-log signal here: this
  # round never launched a worker). STEP 4's mail agent then never sees an unsettled row.
  reconcile_pending_step "3c" ""
fi

# STEP 4 — the reply check again after the round (run_mail_agent.sh → check_replies.py), so the
# confirmations of this round are recorded. Falls back to the deterministic regex sweep when it
# fails (rc!=0) — both are msg_id-idempotent.
if [[ -n "${JOBAPPLY_SKIP_SWEEPS:-}" ]]; then
  echo "[4] post-run mail agent SKIPPED (JOBAPPLY_SKIP_SWEEPS set — test run)"
elif [[ "$MAIL_STEPS" != "on" ]]; then
  echo "[4] mail check skipped (switched off in the settings)"
elif [[ "$MAIL_READY" -ne 1 ]]; then
  echo "[4] post-run mail agent SKIPPED (Gmail reader not set up on this Mac)"
elif tl_reached; then
  # CAP-001 (b): the round's time limit is already used up — no mail agent (an AI call)
  TL_HIT=1
  if (( TL_USER_STOP )); then
    echo "[4] post-run mail agent SKIPPED (stopped by the user)"
  else
    echo "[4] post-run mail agent SKIPPED (the round time limit of $(tl_text) is already reached)"
  fi
else
  echo "[4] post-run mail agent"
  TL_STEP_LABEL=4
  if ! tl_run "$DIR/run_mail_agent.sh"; then
    if (( TL_STOPPED )); then
      time_limit_mail_health   # stopped by the limit: no fallback sweep either
    else
      echo "[4] mail agent failed — falling back to regex sweep"
      tl_run "$DIR/run_mail_sweep.sh" || true
      if (( TL_STOPPED )); then time_limit_mail_health; fi
    fi
  fi
fi

# Cost ledger (2026-07-30): one CSV row per round so config/behavior changes can be
# compared run-over-run. Costs are the API-equivalent meters from the worker traces
# (usage runs on the subscription — this is a comparison series, not a bill).
APPLIES_TODAY=$(sqlite3 "$DATA_ROOT/applications.db" "SELECT COUNT(*) FROM applications WHERE date(applied_at)=date('now');" 2>/dev/null || echo "")
ROUND_COST=$(grep -oE '^\[q[0-9]+\.a[0-9]+ \$[0-9.]+' "$LOG" 2>/dev/null | awk -F'$' '{s+=$2} END {printf "%.2f", s+0}')
MAIL_COST=$(tail -60 "$LOG_DIR/launchd_mail.log" 2>/dev/null | grep -oE '^\[mail-agent \$[0-9.]+' | tail -1 | awk -F'$' '{printf "%.2f", $2+0}')
CSV="$LOG_DIR/costs.csv"
[[ -f "$CSV" ]] || echo "date,applies_today,round_cost_usd,mail_agent_cost_usd,round_rc" > "$CSV"
echo "$(date +%Y-%m-%d),${APPLIES_TODAY},${ROUND_COST:-0},${MAIL_COST:-0},$RC" >> "$CSV"
echo "[cost] round \$${ROUND_COST:-0} + mail \$${MAIL_COST:-0} | applies today: ${APPLIES_TODAY} | ledger: output/costs.csv"

echo "[done] scheduled run complete @ $(date '+%H:%M:%S')"

# RB-1: one-line summary reused from the worker trace's final result when available.
ONELINE=$(printf '%s' "$SUMMARY" | tr '\n' ' ' | cut -c1-300)
# PORT-001 B1: a failed pending-row reconcile never ends silently — its note becomes the
# verdict (and a healthy round degrades to rc 1) when the browser stop did not already speak.
if [[ -z "$BROWSER_STOP_NOTE" && -n "$RECONCILE_NOTE" && "$RC" -eq 0 ]]; then
  RC=1
fi
# BROWSER-001: a browser-tool stop's health note is the verdict Home shows (HOME-001
# reads apply.last_rc + note) — not the generic trace one-liner.
# CAP-001 (b): a round the time limit stopped (or cut short) ends rc 71 whatever else was
# flagged; its health note says so in plain words, with the applications this round made.
if (( TL_HIT )); then
  RC="$(tl_rc)"
  TL_COUNT=0
  TL_WORD="sent"
  [[ "${MODE:-}" == "prepare" ]] && TL_WORD="prepared"
  if type count_used >/dev/null 2>&1 && [[ -n "${USED0:-}" ]]; then
    TL_COUNT=$(( $(count_used 2>/dev/null || echo "$USED0") - USED0 ))
    (( TL_COUNT < 0 )) && TL_COUNT=0
  fi
  TL_NOUN="applications"
  (( TL_COUNT == 1 )) && TL_NOUN="application"
  TIME_LIMIT_NOTE="stopped after $(tl_words) — $TL_COUNT $TL_NOUN $TL_WORD"
  (( TL_USER_STOP )) && TIME_LIMIT_NOTE="stopped by the user — $TL_COUNT $TL_NOUN $TL_WORD"
  BROWSER_STOP_NOTE="$TIME_LIMIT_NOTE"   # the first-priority "stop verdict" slot of the health line below
fi
JOBHEALTH_STATUS_PATH="$DATA_ROOT/output/health_status.json" python3 "$DIR/health_update.py" apply "$RC" "${BROWSER_STOP_NOTE:-${PROVIDER_STOP_NOTE:-${RECONCILE_NOTE:-$ONELINE}}}" || true
if [[ "$RC" -eq 72 ]]; then
  notify "JobApply could not start: sign in to LinkedIn"
elif [[ "$RC" -ne 0 && "$RC" -ne 74 ]]; then
  notify "apply run finished with rc=$RC"
fi
# ANY-USER-001: a signed-out or browserless round also ends the process with its code (the time limit wins: RC=71).
if (( RC == 72 || RC == 67 )); then exit "$RC"; fi
# CAP-001 (b): the one stop code the process itself returns (the lock is released by the EXIT trap).
if (( TL_HIT )); then exit "$RC"; fi
