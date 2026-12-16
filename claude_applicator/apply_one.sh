#!/usr/bin/env bash
# apply_one.sh <job_url> ["context note from the user"]
#
# QUEUE-001 Proposal-1: single-URL apply entry point. The user sends a job link (from
# their phone, recruiter outreach, anywhere); this launches ONE worker invocation
# (claude or pi, per run_config.txt) that applies to exactly that job under the full
# CLAUDE.md contract (Single-URL mode section): suppression checks + caps still bind, relevance gate is skipped (the user
# picked the job); no run window — runs when launched (human-initiated, RUNWIN-001). Mirrors
# run_scheduled.sh's invocation conventions so the worker runs with the same env, guard
# hook, trace and log shapes.
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# MULTI-001: per-user data root (user.env, run logs). Default = script dir = today's behavior.
DATA_ROOT="${JOBAPPLY_DATA:-$DIR}"
# BRAIN-001a: the worker (claude|pi) is dispatched by worker_lib.sh from run_config.txt;
# it also exports JOBAPPLY_WORKER/JOBAPPLY_WORKER_MODEL for the DB stamping.
source "$DIR/worker_lib.sh"
# RENDER-001 Proposal-1 (owner pick "p1", 2026-12-13): the same refresh the scheduled run
# does — rendered CLAUDE.md missing or older than its template / profile.yaml is
# re-rendered BEFORE bind_user.sh's missing-check (TL-050). A failed refresh stops the
# apply here (rc 66, no worker); legacy layout (JOBAPPLY_DATA unset) skips quietly.
source "$DIR/refresh_program.sh"
if ! refresh_program; then
  exit 66
fi
# MULTI-002b: bind the engine directory to THIS user's files before anything reads one
# (fails with a clear message when the user's rendered CLAUDE.md is missing).
bash "$DIR/bind_user.sh" || exit 1
# Where the worker reads the run switches from: the user's run_config.txt when a data
# root is set (absolute), the repo-relative file exactly as before when unset.
RUN_CONFIG_PROMPT="${JOBAPPLY_DATA:+$JOBAPPLY_DATA/}run_config.txt"
if [[ ! -f "$DATA_ROOT/user.env" ]]; then
  echo "ERROR: $DATA_ROOT/user.env not found — run setup/render_templates.py first" >&2
  exit 2
fi
# shellcheck disable=SC1091
source "$DATA_ROOT/user.env"

if [[ -z "${1:-}" ]]; then
  echo "usage: $0 <job_url> [\"context note from $USER_FIRST_NAME\"]"
  exit 2
fi
JOB_URL="$1"
CONTEXT="${2:-}"

# Keep the Mac fully awake for the whole apply (same guard var pattern as run_scheduled.sh).
if [[ -z "${JOBAPPLY_CAFFEINATED:-}" ]]; then
  export JOBAPPLY_CAFFEINATED=1
  exec /usr/bin/caffeinate -dimsu "$0" "$@"
fi

LOG_DIR="$DATA_ROOT/output"; mkdir -p "$LOG_DIR"
# BRAIN-003 Stage 3a / PORT-001: drop any port report from an EARLIER run (a manual apply
# may run long after a scheduled round) — below, "the file exists" then means "written by
# THIS run's launch_chrome.sh". Safe: the launcher reuses our own Chrome wherever it
# finds it in its walk, so no relaunch (and no port change) can be lost.
rm -f "$DATA_ROOT/output/cdp_port"
TS=$(date +%Y%m%d_%H%M%S)
LOG="$LOG_DIR/manual_${TS}.log"
# BROWSER-001 (2026-12-03): ONE browser-tool report per apply — brains' self-test appends
# its verdict (step [1b]), rails' guard appends `- HH:MM:SS BLOCKED browser-by-script (…)`
# lines, and this wrapper stops (rc 67/68) on either signal. Exported before the worker
# (and its guard) runs.
JOBAPPLY_BROWSER_REPORT="$LOG_DIR/browser_report_${TS}.md"
export JOBAPPLY_BROWSER_REPORT
# PORT-001: the configured DevTools port; STEP 1 below may report a walked-up one.
CONFIGURED_PORT="${JOBAPPLY_CDP_PORT:-9222}"
PORT="$CONFIGURED_PORT"
exec > >(tee "$LOG") 2>&1

echo "===== single-URL apply @ $(date '+%Y-%m-%d %H:%M:%S %Z') ====="
echo "url: $JOB_URL"
[[ -n "$CONTEXT" ]] && echo "context: $CONTEXT"

notify() {
  [[ -n "${JOBAPPLY_NO_NOTIFY:-}" ]] && return 0   # test hook: never buzz the dev Mac from the test suite
  local msg=${1//[\"\\]/}
  /usr/bin/osascript -e "display notification \"$msg\" with title \"JobApply\"" >/dev/null 2>&1 || true
}

# --- CAP-001 (b): the single-URL apply stops itself too — the twin of run_scheduled.sh's
# round limit (worker_lib.sh's tl_* functions own the mechanism). Limit:
# JOBAPPLY_APPLY_ONE_MAX_SECONDS (test knob) > APPLY_ONE_MAX_MINUTES in run_config.txt > 30
# minutes; 0 or a non-number never means "no limit". Stop code 71. ---
tl_init APPLY_ONE_MAX_MINUTES 30 "${JOBAPPLY_APPLY_ONE_MAX_SECONDS:-}" apply

# --- LIVE-002 (2026-12-13): provider-failure retry ladder — the single-URL twins of
# run_scheduled.sh's helpers. When the worker run (or the step-0a probe) ended because
# the AI PROVIDER failed — the TL-059 429 burned every attempt on one rate limit — the
# wrapper waits and relaunches the SAME invocation. Classification is brains'
# `worker_provider_failure <trace_file>` (ONE line `<kind>\t<plain reason>` only when
# the run ENDED on a provider failure; kinds: rate_limit, overloaded, server_error,
# timeout, network, auth; `auth` is never retried). The ladder is the
# JOBAPPLY_PROVIDER_RETRY_WAITS knob (default "60 120 240"; test runs use "0 0 0"), at
# most 3 retries. Until brains' classifier lands in worker_lib.sh the guarded call
# degrades to today's no-retry behavior, never an error. ---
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

# --- BROWSER-001 helpers (2026-12-03), the single-URL twins of run_scheduled.sh's: the
# browser is driven ONLY through the playwright browser tools — never a script. The run
# log lives in TWO places today (PATHS-001): the data-root copy below and the
# engine-folder copy the worker actually writes (its prompt names it relative to its
# working directory); a worker-written signal counts in either. BROWSER-002 (2026-12-12):
# `RED FLAG: BROWSER_CLICK` (two click timeouts in a row) stops like BROWSER_TOOL. ---
browser_run_log_copies() {
  printf '%s\n' "$RUN_LOG" "$DIR/output/$(basename "$RUN_LOG")"
}

browser_stop_reason() {
  if [[ -f "$JOBAPPLY_BROWSER_REPORT" ]] && grep -q "BLOCKED" "$JOBAPPLY_BROWSER_REPORT" 2>/dev/null; then
    printf 'the guard blocked a browser-by-script attempt (see %s)\n' "$(basename "$JOBAPPLY_BROWSER_REPORT")"
    return 0
  fi
  local f
  while IFS= read -r f; do
    # BROWSER-002 (2026-12-12): two browser_click timeouts in a row — same stop as a
    # broken tool: the apply ends, rc 68, report section.
    if [[ -f "$f" ]] && grep -q "RED FLAG: BROWSER_CLICK" "$f" 2>/dev/null; then
      printf 'the browser could not click on the page twice in a row — the apply stopped (RED FLAG: BROWSER_CLICK in %s)\n' "$(basename "$f")"
      return 0
    fi
    if [[ -f "$f" ]] && grep -q "RED FLAG: BROWSER_TOOL" "$f" 2>/dev/null; then
      printf 'the worker reported the browser tool broken (RED FLAG: BROWSER_TOOL in %s)\n' "$(basename "$f")"
      return 0
    fi
  done < <(browser_run_log_copies)
  return 1
}

append_stop_section() {
  # $1 = the attempt's trace summary (trace_result.py summary). Says WHY the apply
  # stopped, in the report itself.
  local qsum="$1"
  {
    printf '\n## Apply stopped %s\n\n' "$(date '+%H:%M:%S')"
    printf -- '- attempt: single-URL manual\n'
    printf -- '- trace summary: %s\n' "${qsum:-(no summary in trace)}"
  } >> "$JOBAPPLY_BROWSER_REPORT"
}

# Same lock domain as the scheduled run (output/.apply.lock) — a single-URL apply must never
# overlap the 05:01 round (double-apply risk). Stale-pid aware, single retake attempt.
LOCKDIR="$LOG_DIR/.apply.lock"
acquire_lock() {
  if mkdir "$LOCKDIR" 2>/dev/null; then echo $$ > "$LOCKDIR/pid"; return 0; fi
  local pid; pid=$(cat "$LOCKDIR/pid" 2>/dev/null || echo "")
  if [[ -z "$pid" ]]; then sleep 1; pid=$(cat "$LOCKDIR/pid" 2>/dev/null || echo ""); fi
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then return 1; fi
  rm -rf "$LOCKDIR"
  if mkdir "$LOCKDIR" 2>/dev/null; then echo $$ > "$LOCKDIR/pid"; return 0; fi
  return 1
}
if ! acquire_lock; then
  echo "[lock] another apply run is live (pid $(cat "$LOCKDIR/pid" 2>/dev/null)) — refusing to start"
  notify "single-URL apply refused: another apply run is live"
  exit 1
fi
trap 'rm -rf "$LOCKDIR"' EXIT

# STEP 0u — CVUPLOAD-001: the same CV preparation run_scheduled.sh does (prepare_uploads.py
# copies the profile's CV(s) into <data>/output/uploads, the one folder the browser tool may
# upload from). No CV ready = no apply: rc 70, before the probe and any worker.
UPLOADS_OUT="$(python3 "$DIR/prepare_uploads.py" 2>&1)"; UPLOADS_RC=$?
printf '%s\n' "$UPLOADS_OUT"
if (( UPLOADS_RC != 0 )); then
  notify "single-URL apply STOPPED: your CV file is not ready (rc 70)"
  exit 70
fi

# STEP 0a — intelligence check (BRAIN-003): the same probe run_scheduled.sh runs before a
# round. A single-URL apply whose brain cannot answer stops here, before the worker (and
# the browser) starts. `bash …` because worker_lib.sh is tracked as mode 100644.
# LIVE-002: the probe gets the same provider-retry ladder as the scheduled round's (the
# probe's full output is saved for brains' classifier; the guarded call means a failure
# classifies as "not a provider failure" until worker_provider_failure lands).
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"   # the same PATH the worker gets below
PROBE_TRACE="$LOG_DIR/probe_failure_${TS}.log"
probe_step() { bash "$DIR/worker_lib.sh" probe >"$PROBE_FILE" 2>&1; }   # redirects live INSIDE the step, so tl_run's own lines reach the log
run_probe() {
  PROBE_FILE="$LOG_DIR/probe_out_${TS}.tmp"
  TL_STEP_LABEL=0a
  tl_run probe_step
  PROBE_RC=$?
  PROBE_OUT="$(cat "$PROBE_FILE" 2>/dev/null)"; rm -f "$PROBE_FILE"
  if (( TL_STOPPED )); then   # CAP-001 (b): a hung probe ends the apply (rc 71)
    notify "single-URL apply stopped: the time limit ($(tl_words)) was reached"
    exit 71
  fi
  [[ -n "$PROBE_OUT" ]] && printf '%s\n' "$PROBE_OUT"
  printf '%s\n' "$PROBE_OUT" > "$PROBE_TRACE" 2>/dev/null || true
}
run_probe
PROBE_RETRIES=0
PROBE_KIND=""
while [[ "$PROBE_RC" -ne 0 ]]; do
  PFAIL="$(provider_failure_kind "$PROBE_TRACE")"
  PROBE_KIND=""
  [[ -n "$PFAIL" ]] && PROBE_KIND="${PFAIL%%$'\t'*}"
  PROBE_REASON=""
  [[ -n "$PFAIL" ]] && PROBE_REASON="${PFAIL#*$'\t'}"
  if [[ -z "$PROBE_KIND" || "$PROBE_KIND" == "auth" || "$PROBE_RETRIES" -ge 3 ]]; then
    break   # not a retryable provider failure (or `auth`), or the ladder is spent
  fi
  WAIT_N="$(provider_retry_wait "$(( PROBE_RETRIES + 1 ))")"
  echo "[0a] the AI provider did not answer (${PROBE_REASON:-$PROBE_KIND}) — waiting $WAIT_N s, retry $(( PROBE_RETRIES + 1 ))/3"
  sleep "$WAIT_N"
  PROBE_RETRIES=$(( PROBE_RETRIES + 1 ))
  run_probe
done
if [[ "$PROBE_RC" -ne 0 ]]; then
  if [[ -n "$PROBE_KIND" && "$PROBE_KIND" != "auth" && "$PROBE_RETRIES" -ge 3 ]]; then
    echo "[0a] the AI provider did not answer after 3 retries (${PROBE_REASON:-$PROBE_KIND}) — not starting the apply"
  else
    echo "[0a] FAILED — the AI cannot be reached; not starting the apply"
  fi
  notify "single-URL apply stopped: the AI cannot be reached"
  exit 65
fi

# STEP 1 — cold-open the logged-in Chrome (BRAIN-003 Stage 3a / PORT-001): the same
# launcher + port read as run_scheduled.sh STEP 1. The 0a probe above stays FIRST —
# nothing opens Chrome before the round knows its brain answers. The launcher never
# drives a foreign browser: when the configured port is held by another program it walks
# up (at most 20 tries) and reports the chosen port in output/cdp_port (deleted above) +
# as the LAST stdout line `CDP_PORT=<n>`; per-conflict lines: `CDP_PORT_IN_USE=<p>: <name>`.
echo "[1] launch_chrome.sh"
LC_OUT="$(bash "$DIR/launch_chrome.sh" 2>&1)"; LC_RC=$?
printf '%s\n' "$LC_OUT"
if (( LC_RC != 0 )); then
  echo "[1] FAILED — aborting single-URL apply"
  notify "single-URL apply stopped: launch_chrome.sh failed"
  exit 1
fi
# PORT-001: the reported port replaces the configured one for the worker export below.
REPORTED="$(cat "$DATA_ROOT/output/cdp_port" 2>/dev/null || true)"
if [[ "$REPORTED" =~ ^[0-9]+$ ]]; then
  PORT="$REPORTED"
fi
# Exactly ONE line saying which port this apply drives and why it differs (or not).
IN_USE="$(printf '%s\n' "$LC_OUT" | sed -n 's/^CDP_PORT_IN_USE=[0-9]*: //p' | head -1)"
if [[ -n "$IN_USE" ]]; then
  echo "[1] CDP port $PORT (configured $CONFIGURED_PORT: in use by $IN_USE)"
else
  echo "[1] CDP port $PORT (configured $CONFIGURED_PORT: reused)"
fi
# PORT-001: the REPORTED port, exported before the self-test below and the worker (whose
# .mcp.json / pi guard extension expand it at start) — one value for both.
export JOBAPPLY_CDP_PORT="$PORT"

# STEP 1b — browser tool self-test (BROWSER-001, 2026-12-03): before the worker, prove
# with ONE real playwright-MCP call chain (no AI involved) that the browser tools work on
# the Chrome STEP 1 just opened/verified. Fail (or missing python3 / missing selftest
# script — never a silent skip) => rc 67, no worker. Dev-only escape hatch:
# JOBAPPLY_SKIP_BROWSER_SELFTEST=1 (NEVER on a user machine).
echo "[1b] browser tool self-test (port ${JOBAPPLY_CDP_PORT})"
SELFTEST_RC=0
ST_REASON=""
if [[ -n "${JOBAPPLY_SKIP_BROWSER_SELFTEST:-}" ]]; then
  echo "[1b] SKIPPED — JOBAPPLY_SKIP_BROWSER_SELFTEST=1 (dev/test only): ASSUMING the playwright browser tool works without proof. NEVER set this on a user machine."
elif [[ ! -f "$DIR/browser_selftest.py" ]]; then
  SELFTEST_RC=67
  ST_REASON="browser_selftest.py missing from the engine folder ($DIR)"
  echo "[1b] BROWSER_SELFTEST=fail reason=$ST_REASON"
elif ! command -v python3 >/dev/null 2>&1; then
  SELFTEST_RC=67
  ST_REASON="python3 not found on PATH"
  echo "[1b] BROWSER_SELFTEST=fail reason=$ST_REASON"
else
  ST_OUT="$(python3 "$DIR/browser_selftest.py" --port "$JOBAPPLY_CDP_PORT" --report "$JOBAPPLY_BROWSER_REPORT" 2>&1)"
  SELFTEST_RC=$?
  [[ -n "$ST_OUT" ]] && printf '%s\n' "$ST_OUT"
  ST_RESULT="$(printf '%s\n' "$ST_OUT" | grep '^BROWSER_SELFTEST=' | tail -1)"
  [[ -n "$ST_RESULT" ]] || ST_RESULT="(browser_selftest.py printed no BROWSER_SELFTEST line)"
  echo "[1b] $ST_RESULT"
  if (( SELFTEST_RC != 0 )); then
    ST_REASON="$(printf '%s\n' "$ST_RESULT" | sed -n 's/^BROWSER_SELFTEST=fail reason=//p')"
    [[ -n "$ST_REASON" ]] || ST_REASON="browser_selftest.py exited rc=$SELFTEST_RC without a fail line"
  fi
fi
if (( SELFTEST_RC != 0 )); then
  [[ -f "$JOBAPPLY_BROWSER_REPORT" ]] || printf '# Browser tool report — %s\n\n- %s SELFTEST FAIL: %s\n' \
    "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$(date '+%H:%M:%S')" "$ST_REASON" > "$JOBAPPLY_BROWSER_REPORT"
  echo "[browser] STOPPED before the apply: the Playwright tool does not work — report: $JOBAPPLY_BROWSER_REPORT"
  notify "single-URL apply STOPPED: the Playwright browser tool does not work (rc 67)"
  exit 67
fi

# Worker env — identical to run_scheduled.sh STEP 3.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export BASH_DEFAULT_TIMEOUT_MS=300000
export JOBAPPLY_GUARD=1
# DBTOOL-001 (2026-12-13): rails' role marker — an 'apply' worker session (record.py, the
# ONLY writer of applications, is allowed for this role; every other write stays denied,
# reads stay free).
export JOBAPPLY_ROLE=apply
# LIVE-001: the single-URL job is HAND-PICKED by the user — the relevance gate is skipped
# for exactly that reason (the prompt says so below), and the language gate belongs to
# that same relevance funnel. So the posting-languages gate is OFF here BY DESIGN:
# JOBAPPLY_POSTING_LANGUAGES exports empty = the worker never runs job_language.py and
# no lang_checks stamp is required for this apply (the rails guard sees the same empty
# value and stays off).
export JOBAPPLY_POSTING_LANGUAGES=""
# CAP-001: this apply is ONE job — record.py refuses a second pending/prepared row beyond
# it (the daily cap is read from run_config.txt by record.py itself, as in a round).
export JOBAPPLY_ROUND_LIMIT=1 JOBAPPLY_ROUND_START="$(date -u '+%Y-%m-%d %H:%M:%S')"
# PORT-001: JOBAPPLY_CDP_PORT (the REPORTED port) is already exported above STEP 1b —
# the self-test attached to exactly this value; .mcp.json and the pi guard extension
# expand ${JOBAPPLY_CDP_PORT:-9222} at worker start.

cd "$DIR" || { echo "cannot cd to $DIR — aborting"; exit 1; }

RUN_LOG="$LOG_DIR/run_${TS}_manual.log"
NDJSON="$LOG_DIR/agent_${TS}_manual.ndjson"

PROMPT="SINGLE-URL MODE (see the 'Single-URL mode' section of CLAUDE.md). This unattended invocation applies to EXACTLY ONE job, hand-picked by $USER_FIRST_NAME: $JOB_URL . The relevance gate is skipped ($USER_FIRST_NAME picked it) but ALL suppression checks (dedup, cooldown, active-pipeline, blocklist, ghost, duplicate-posting) and the daily cap still bind. Read $RUN_CONFIG_PROMPT fresh and obey MODE for the submit gate. This run's log is $RUN_LOG — an ABSOLUTE path: append your entries and APPLY markers there EXACTLY (never a relative output/… copy; PATHS-001), wrap up with the 'SINGLE URL COMPLETE' marker, and end with a one-line result."
PROMPT="$PROMPT CVs are uploaded ONLY from $DATA_ROOT/output/uploads/<exact CV file name> (an ABSOLUTE path; the wrapper put them there)."
if [[ -n "$CONTEXT" ]]; then
  PROMPT="$PROMPT Context from $USER_FIRST_NAME (record in run log + DB notes; NOT answer-bank material): $CONTEXT"
fi

echo "[2] launching worker — trace=$(basename "$NDJSON")"
# BRAIN-001a: worker_lib.sh launches the selected harness and stamps
# JOBAPPLY_WORKER/JOBAPPLY_WORKER_MODEL; rc=64 = launch refused (unknown WORKER / pi
# without WORKER_MODEL) — the reason is on stderr, which the tee above puts in this log.
# LIVE-002: a run that ENDED on an AI-provider failure (brains' worker_provider_failure,
# guarded until it lands in worker_lib.sh) is retried on the JOBAPPLY_PROVIDER_RETRY_WAITS
# ladder — the SAME single-URL invocation relaunched, at most 3 retries; `auth` is never
# retried; after 3 spent retries the apply ends rc 69 (reconcile + orphan checks below
# still run).
P_RETRIES=0
while :; do
  TL_STEP_LABEL=2
  if tl_gate; then RC=71; break; fi   # CAP-001 (b): the time limit — launch nothing more
  _load_user_keys 2>/dev/null || true   # keys in THIS shell too (the provider-failure reason scrub reads them)
  worker_step() { invoke_worker "$PROMPT" 100 </dev/null >"$NDJSON"; }   # the redirects live INSIDE the step, so tl_run's own lines reach the log
  tl_run worker_step
  RC=$?
  echo "[2] worker exited rc=$RC"
  if (( TL_STOPPED )); then RC=71; break; fi   # CAP-001 (b): stopped by the limit (the line is printed)
  PFAIL=""
  [[ -s "$NDJSON" ]] && PFAIL="$(provider_failure_kind "$NDJSON")"
  [[ -z "$PFAIL" ]] && break
  PKIND="${PFAIL%%$'\t'*}"
  PREASON="${PFAIL#*$'\t'}"
  if [[ "$PKIND" == "auth" || "$P_RETRIES" -ge 3 ]]; then
    if [[ "$PKIND" == "auth" ]]; then
      echo "[2] the AI provider refused the credentials (${PREASON:-auth}) — ending the apply (auth is not retried)"
    else
      echo "[2] the AI provider did not answer after 3 retries (${PREASON:-$PKIND}) — ending the apply"
    fi
    RC=69
    break
  fi
  WAIT_N="$(provider_retry_wait "$(( P_RETRIES + 1 ))")"
  echo "[2] the AI provider did not answer (${PREASON:-$PKIND}) — waiting $WAIT_N s, retry $(( P_RETRIES + 1 ))/3"
  sleep "$WAIT_N"
  P_RETRIES=$(( P_RETRIES + 1 ))
done

SUMMARY="(no final summary in trace)"
if [[ -s "$NDJSON" ]]; then
  # STREAM-001: shared trace reader for both worker dialects (claude stream-json AND
  # pi --mode json); the "?" default keeps an unknown cost printed as unknown.
  SUMMARY=$(python3 "$DIR/trace_result.py" summary "$NDJSON")
  COST=$(python3 "$DIR/trace_result.py" cost "$NDJSON" "?")
  echo "[3] cost_usd=$COST"
fi
echo "[3] result: $SUMMARY"

# PORT-001 B1 (2026-12-13): settle leftover status='pending' rows BEFORE the browser-stop
# check, so the rc 68 early-exit path is covered too — a live submit writes its pending row
# before the final Submit click; a worker cut off between that INSERT and the finalise UPDATE
# leaves one behind wherever this apply ends. Same check as run_scheduled.sh's [3c], for this
# one job. No guard hook binds here (wrapper-only, see reconcile_pending.py's docstring); it
# runs after the round's DB work and before db_report.sh, so the mirror shows settled rows.
RECONCILE_NOTE=""
if [[ -f "$DATA_ROOT/applications.db" ]]; then
  echo "[3] reconcile pending rows"
  RECONCILE_OUT="$(python3 "$DIR/reconcile_pending.py" --apply --db "$DATA_ROOT/applications.db" --run-log "$RUN_LOG" --run-log "$DIR/output/$(basename "$RUN_LOG")" 2>&1)"
  RECONCILE_RC=$?
  printf '%s\n' "$RECONCILE_OUT" | sed 's/^/[3] /'
  RECONCILE_LINE="$(printf '%s\n' "$RECONCILE_OUT" | grep '^reconcile_pending:' | tail -1)"
  if (( RECONCILE_RC != 0 )) || [[ -z "$RECONCILE_LINE" ]]; then
    echo "[3] WARNING: pending-row reconcile failed (rc=$RECONCILE_RC) — leftover pending rows may need a manual check"
    notify "single-URL apply: pending-row reconcile failed (rc=$RECONCILE_RC)"
    (( RC == 0 )) && RC=1
  fi
  RECONCILE_STALE="$(printf '%s' "${RECONCILE_LINE:-}" | sed -nE 's/.*, ([0-9]+) stale$/\1/p')"
  if [[ -n "$RECONCILE_STALE" ]] && (( RECONCILE_STALE > 0 )); then
    notify "single-URL apply: $RECONCILE_STALE stale pending row(s) — see the run log"
  fi
else
  echo "[3] no applications.db — nothing to reconcile"
fi

# BROWSER-001/002, after the worker: a `BLOCKED browser-by-script` line the guard wrote
# into this apply's browser report, the worker's `RED FLAG: BROWSER_TOOL`, or the
# worker's `RED FLAG: BROWSER_CLICK` (two click timeouts in a row) means this apply was
# NOT driven cleanly through the playwright tools — stop (rc 68) and say WHY in the
# report. Either run-log copy counts (PATHS-001).
if BROWSER_REASON="$(browser_stop_reason)"; then
  if [[ "$BROWSER_REASON" == "the browser could not click"* ]]; then
    echo "[browser] STOPPED: the browser could not click on the page twice in a row — the apply stopped — report: $JOBAPPLY_BROWSER_REPORT"
  else
    echo "[browser] STOPPED: the worker did not use the browser tool — $BROWSER_REASON — report: $JOBAPPLY_BROWSER_REPORT"
  fi
  append_stop_section "$SUMMARY"
  RC=68
  notify "single-URL apply STOPPED: the browser could not click twice in a row or the tool was bypassed (rc 68)"
  ./db_report.sh >/dev/null 2>&1 || true
  echo "===== stopped @ $(date '+%Y-%m-%d %H:%M:%S %Z') ====="
  exit "$RC"
fi

# Completion + orphan checks (same idea as run_scheduled.sh STEP 3b, one job's worth).
if [[ -f "$RUN_LOG" ]]; then
  if ! grep -q "SINGLE URL COMPLETE" "$RUN_LOG"; then
    echo "[4] WARNING: no 'SINGLE URL COMPLETE' marker — worker was likely cut off; check $RUN_LOG"
    notify "single-URL apply may be incomplete — check the run log"
  fi
  # grep -c prints the count (0 included) even when nothing matches — no || fallback,
  # it would append a SECOND 0 and break the arithmetic ("0\n0", seen on the smoke test).
  ORPHANS=$(grep -c "^APPLY START" "$RUN_LOG" 2>/dev/null); ORPHANS=${ORPHANS:-0}
  ENDS=$(grep -c "^APPLY END" "$RUN_LOG" 2>/dev/null); ENDS=${ENDS:-0}
  if (( ORPHANS > ENDS )); then
    echo "[4] ORPHAN APPLY: an APPLY START has no END — a half-filled form may sit in a browser tab"
    notify "single-URL apply left an unfinished form — review the browser"
  fi
else
  echo "[4] WARNING: worker wrote no run log ($RUN_LOG missing) — check the trace"
fi

./db_report.sh >/dev/null 2>&1 || true
if (( RC == 71 )); then
  notify "single-URL apply stopped: the time limit ($(tl_words)) was reached"
else
  notify "single-URL apply done: ${SUMMARY:0:120}"
fi
echo "===== done @ $(date '+%Y-%m-%d %H:%M:%S %Z') ====="
exit "$RC"
