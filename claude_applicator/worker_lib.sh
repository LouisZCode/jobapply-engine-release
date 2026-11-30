#!/usr/bin/env bash
# worker_lib.sh — BRAIN-001a (port of WORKER-001): pluggable worker invocation.
#
# ONE dispatch point for every wrapper that spawns an agent CLI. Selected by two knobs
# in run_config.txt, read FRESH from disk on every call — so the AI that runs
# applications is a setting (the app's Connections page writes it), switched between
# rounds without touching code:
#
#   WORKER: claude        claude (default) | pi
#   WORKER_MODEL:         model id passed to the harness (claude default
#                         claude-haiku-5-5; pi has NO default — a nameless pi run is
#                         refused, the model that ran must be recorded)
#
# API:
#   worker_name             echo the selected worker (claude|pi); rc=64 + stderr on an
#                           unknown value (fail CLOSED: a typo must never silently run 50
#                           applies on the wrong harness)
#   worker_model <default>  echo WORKER_MODEL from run_config.txt, or <default> if unset
#   invoke_worker <prompt> <max_turns>
#                           run the selected worker with the prompt; stdin/stdout/stderr
#                           and the exit code pass through untouched (callers keep their
#                           own `</dev/null >"$NDJSON"` redirections and `RC=$?` reads).
#                           rc=64 = launch REFUSED — the stderr line says why (unknown
#                           WORKER, or pi without WORKER_MODEL); treat it as a failed run.
#                           Before building the argv it calls _load_user_keys() below, so
#                           every launch (both branches) inherits the user's stored keys.
#   probe_worker            BRAIN-003: ONE real call that decides whether the chosen
#                           intelligence answers — the routine runs it before every
#                           round (a refused/failed probe stops the round before
#                           LinkedIn). Fixed prompt "Reply with exactly: ok"; the SAME
#                           argv invoke_worker builds (both binary overrides, the pi
#                           sandbox, the --skill rule), under timeout|gtimeout (claude
#                           60s, pi 90s) when one is on PATH, else without. Harness
#                           stdout/stderr are captured to temp files — NOTHING passes
#                           through; a real run prints EXACTLY ONE stdout line:
#                           "[probe] <worker>/<model> answered: <reply, first 80
#                           chars>" (rc 0 = harness exited 0 AND the reply contains
#                           ok, case-insensitive) or "[probe] FAILED (<worker>/<model>):
#                           <reason, <=200 chars>" (rc 65). Refusals match
#                           invoke_worker: rc 64, the usual stderr line, nothing
#                           launched. Temp output files and the pi agent dir are
#                           removed on EVERY path. probe_worker [worker] [model]:
#                           the arguments override the knobs (BRAIN-003 brief B1) —
#                           worker must be claude|pi, model replaces WORKER_MODEL on
#                           either branch — so the Connections page can test one
#                           provider before it is saved as the choice. Never a key:
#                           every loaded key VALUE is scrubbed to <key> before the
#                           one line is printed; never the environment: no stamp.
#
# Both branches stamp what ACTUALLY ran by exporting JOBAPPLY_WORKER/JOBAPPLY_WORKER_MODEL
# (the routine echoes them into the applications.worker/model columns; the model must
# never self-report its identity).
#
# Env overrides (production behavior identical when unset — for tests and productized
# copies only):
#   WORKER_LIB_CONFIG   path to the knobs file (default: ${JOBAPPLY_DATA:+$JOBAPPLY_DATA/}run_config.txt
#                       — the user's file when a data root is set, else the repo-relative
#                       run_config.txt of the wrappers' working directory)
#   WORKER_CLAUDE_BIN   claude branch binary     (default: $HOME/.local/bin/claude)
#   WORKER_PI_BIN       pi branch binary         (default: pi on PATH, else $HOME/.pi/agent/bin/pi)
#   WORKER_LIB_KEYS_FILE path to the key store _load_user_keys() reads (default: the
#                       per-user store $JOBAPPLY_DATA/app/keys.json, else the legacy
#                       app/keys.json next to the repo — the same lookup as without it)
#   WORKER_LIB_DRY_RUN=1  print the argv (one token per line) instead of executing
#                         (probe_worker prints "probe-argv:" first, then the tokens)
#
# Sub-command (run EXECUTED — `bash worker_lib.sh probe`, the way the routine calls
# it — never sourced; the guard at the bottom keeps sourcing a pure library):
#   probe [worker] [model]  run probe_worker and exit with its rc (BRAIN-003). No
#                         argument: the saved knobs decide. With arguments the knobs
#                         are overridden (worker: claude|pi, else the unknown-WORKER
#                         refusal, rc 64; model: replaces WORKER_MODEL). A model
#                         without a worker, or a third argument: one usage line, rc
#                         64. Unknown sub-command: one usage line, rc 64.
#
# Tests: app/tests/test_worker_lib.py (runs this library under WORKER_LIB_DRY_RUN=1;
# the probe cases use fake binaries — never a real claude or pi).
# Pi rails: the pi branch loads .pi/extensions/jobapply-guard.ts — the same armed
# guard_hook.py brains Claude gets (it only enforces when the wrapper exported
# JOBAPPLY_GUARD=1, exactly like the Claude wiring), and that extension registers the
# playwright/sqlite MCP servers from the JOBAPPLY_* environment, so nothing is
# hard-coded per user. Print mode stays pi's default (final text on stdout) so the
# wrappers' result-line greps keep working.

WORKER_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKER_CONFIG_PATH="${WORKER_LIB_CONFIG:-${JOBAPPLY_DATA:+$JOBAPPLY_DATA/}run_config.txt}"

# pi's own install location is not on PATH by default — add it when it exists so the pi
# branch can launch without an absolute binary path.
[[ -d "$HOME/.pi/agent/bin" ]] && export PATH="$HOME/.pi/agent/bin:$PATH"

# Read one `KEY: value` from the knobs file (same sed idiom the wrappers use for
# MODE/DAILY_APPLY_CAP), strip inline comments and surrounding whitespace, fresh per call.
# ALWAYS returns 0 — a missing/unreadable knobs file must default, never kill a caller
# that runs under set -e/pipefail.
worker_knob() {
  local v=""
  v="$(sed -n "s/^$1:[[:space:]]*\([^#]*\).*/\1/p" "$WORKER_CONFIG_PATH" 2>/dev/null | head -1)" || true
  v="${v%"${v##*[![:space:]]}"}"   # trim trailing whitespace
  v="${v#"${v%%[![:space:]]*}"}"   # trim leading whitespace
  printf '%s\n' "$v"
  return 0
}

# BRAIN-003: the one refusal line for an unknown worker — worker_name (a knob typo)
# and probe_worker (an explicit probe argument) both print it, so the same mistake
# refuses identically wherever it is caught. Stderr only, rc 64: fail CLOSED, a typo
# must never silently run 50 applies on the wrong harness.
_refuse_unknown_worker() {
  printf 'worker_lib: unknown WORKER "%s" in %s (expected claude|pi) — refusing to launch\n' \
    "$1" "$WORKER_CONFIG_PATH" >&2
  return 64
}

worker_name() {
  local w
  w="$(worker_knob WORKER)"
  w="${w:-claude}"
  case "$w" in
    claude|pi) printf '%s\n' "$w" ;;
    *) _refuse_unknown_worker "$w" ;;
  esac
}

worker_model() {
  local m
  m="$(worker_knob WORKER_MODEL)"
  printf '%s\n' "${m:-$1}"
}

# BRAIN-001c: put the user's stored API keys into this shell's environment, so whatever
# invoke_worker launches inherits them (pi's built-in providers read ZAI_API_KEY,
# ZAI_CODING_CN_API_KEY, OPENAI_API_KEY, OPENROUTER_API_KEY). The tower's one-time
# spawn injection only ever saw the old single-user file — a key saved after the app
# started, or any per-user key, never reached the worker.
#
# BRAIN-003 Stage 3a — one Z.ai key, two platform names; the model id picks the
# platform: `zai/<model>` = the Coding-Plan endpoint api.z.ai and reads ZAI_API_KEY;
# `zai-coding-cn/<model>` = the Coding-Plan endpoint open.bigmodel.cn and reads
# ZAI_CODING_CN_API_KEY (pi 1.7.0 catalog). ONE stored provider `zai` is ONE Z.ai key
# that may belong to either platform, so it is exported under BOTH names; a legacy
# stored `zai_cn` entry keeps its single mapping.
#
# Key file: the per-user store at $JOBAPPLY_DATA/app/keys.json, or — when no data root
# is set — the old single-user layout at app/keys.json next to the repo. A missing file
# means nothing to do. WORKER_LIB_KEYS_FILE, when set, names the store outright (test
# override — see the header's env overrides); unset, the lookup above runs unchanged.
# One python3 call turns the JSON into `provider:ENV_NAME=value` lines — one line per
# exported variable, a stored `zai` entry under BOTH platform names, a legacy `zai_cn`
# entry under its one; the shell reads them with IFS= read -r (no splitting), splits
# provider / env name / value on the FIRST ':' and the FIRST '=' — a value may itself
# contain '=' or ':' — and exports each. The file is what the user saved LAST, so it
# wins over a value already in the environment; a provider absent from the file leaves
# the environment alone. Values are NEVER echoed — only names: the log line
# "[worker_lib] keys loaded: <providers>" (each STORED provider once), plus in
# WORKER_LIB_DRY_RUN=1 mode one `key-env: <ENV_NAME>` line per exported variable.
#
# The python half of _load_user_keys: prints `provider:ENV_NAME=value` lines for every
# key stored in the key file. Kept in its own function so the heredoc stays at shell top
# level — bash 3.2 (macOS's /bin/bash) mis-parses a heredoc nested inside a command
# substitution. Empty/unreadable store: prints nothing, exits 0.
_keys_env_lines() {
  python3 - "$1" <<'PY'
import json
import sys

# BRAIN-003 Stage 3a: provider id -> tuple of env names (the same mapping lib/keys.py's
# PROVIDERS carry, one Z.ai key under both platform names). A stored `zai` entry exports
# under BOTH names; a legacy `zai_cn` entry keeps its single mapping. The ORDER matters:
# zai_cn FIRST, so when the store transiently holds BOTH zai and zai_cn the zai entry is
# exported LAST and wins the shared ZAI_CODING_CN_API_KEY (last export wins). The model
# id picks the platform: zai/<model> = api.z.ai (ZAI_API_KEY); zai-coding-cn/<model> =
# open.bigmodel.cn (ZAI_CODING_CN_API_KEY); pi 1.7.0 catalog.
MAPPING = (
    ("zai_cn", ("ZAI_CODING_CN_API_KEY",)),
    ("zai", ("ZAI_API_KEY", "ZAI_CODING_CN_API_KEY")),
    ("codex", ("OPENAI_API_KEY",)),
    ("openrouter", ("OPENROUTER_API_KEY",)),
)
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    raise SystemExit(0)  # unreadable store: nothing to inject, never an error
for provider, env_names in MAPPING:
    key = (data.get(provider) or {}).get("key") or ""
    if not key:  # skip empty values
        continue
    for env_name in env_names:
        # one line per exported variable: provider:ENV_NAME=value — the shell takes
        # everything after the FIRST '=' as the value (it may contain '=' or ':')
        print("%s:%s=%s" % (provider, env_name, key))
PY
}

_load_user_keys() {
  # BRAIN-003: the NAMES of the key variables this call exported — never values —
  # published as a GLOBAL for probe_worker's key scrub. Reset FIRST (before the early
  # returns) so a later call with fewer stored keys never leaves stale names behind.
  WORKER_KEY_NAMES=()
  local key_file="${WORKER_LIB_KEYS_FILE:-}"
  if [[ -z "$key_file" ]]; then
    key_file="${JOBAPPLY_DATA:+$JOBAPPLY_DATA/app/}keys.json"
    if [[ -z "${JOBAPPLY_DATA:-}" ]]; then
      key_file="$WORKER_LIB_DIR/../app/keys.json"
    fi
  fi
  [[ -f "$key_file" ]] || return 0
  local line provider rest name value env_name joined="" py_out="" seen=""
  local loaded=() names=()
  # BRAIN-003 Stage 3a: one python3 call prints `provider:ENV_NAME=value` lines — one
  # per exported variable, a stored `zai` entry under BOTH platform names (captured,
  # not piped — a pipe would run this loop in a subshell and lose the exports); the
  # shell reads each line WHOLE (IFS= read -r), splits provider / env name / value on
  # the FIRST ':' and the FIRST '=' — a value may itself contain '=' or ':' — and
  # exports each below.
  py_out="$(_keys_env_lines "$key_file")" || true
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    provider="${line%%:*}"
    rest="${line#*:}"
    name="${rest%%=*}"
    value="${rest#*=}"
    [[ -n "$provider" && -n "$name" && -n "$value" ]] || continue
    export "$name=$value"
    loaded+=("$name")
    # each STORED provider is logged ONCE however many env names it exports: a zai
    # entry logs exactly `zai` (never "zai, zai" and never "zai, zai_cn"); a legacy
    # zai_cn entry logs `zai_cn`. seen = the providers already listed.
    case " $seen " in
      *" $provider "*) : ;;
      *) seen="$seen $provider"
         names+=("$provider") ;;
    esac
  done <<< "$py_out"
  # BRAIN-003: fill the scrub list. Guarded expansion: under set -u (run_scheduled.sh
  # sources this library with set -uo pipefail) expanding an EMPTY array as
  # "${arr[@]}" dies as "unbound variable" — always count first, exactly like the
  # ${#names[@]} guard below.
  [[ ${#loaded[@]} -gt 0 ]] && WORKER_KEY_NAMES=("${loaded[@]}")
  [[ ${#names[@]} -gt 0 ]] || return 0
  joined="${names[0]}"
  for ((i = 1; i < ${#names[@]}; i++)); do
    joined="$joined, ${names[i]}"
  done
  # dry run prints to stdout (part of the reported argv); a real run logs to stderr, which
  # the wrappers tee into the run log — stdout is the worker's trace and stays JSON-only.
  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    printf '[worker_lib] keys loaded: %s\n' "$joined"
  else
    printf '[worker_lib] keys loaded: %s\n' "$joined" >&2
  fi
  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    for env_name in "${loaded[@]}"; do
      printf 'key-env: %s\n' "$env_name"
    done
  fi
}

# BRAIN-003: the argv the selected harness runs — built ONCE here so invoke_worker()
# and probe_worker() launch byte-for-byte the same thing (a probe answers "can this
# brain run a round" only if it runs what a round runs; the existing dry-run tests
# prove invoke_worker's printed argv is unchanged). Inputs: $1 = worker (claude|pi,
# the caller already validated), $2 = prompt, $3 = max turns (claude branch only),
# $4 = OPTIONAL model override (BRAIN-003: the probe's explicit
# `probe <worker> <model>` argument — non-empty it replaces the WORKER_MODEL knob on
# BOTH branches; invoke_worker never passes it). Sets the global array WORKER_ARGV,
# WORKER_MODEL_ID (the resolved model, for the identity stamp and the [probe] line)
# and — pi branch only — WORKER_AGENT_DIR, a fresh temporary PI_CODING_AGENT_DIR the
# CALLER must remove (invoke_worker after the run; probe_worker on EVERY path).
# rc=64 with the usual stderr line when pi has no WORKER_MODEL. bash 3.2: no namerefs
# — the array travels as a global.
_worker_argv() {
  local worker="$1" prompt="$2" max_turns="$3" model_override="${4:-}"
  local model pi_bin skill_dir
  WORKER_ARGV=()
  WORKER_AGENT_DIR=""
  WORKER_MODEL_ID=""
  case "$worker" in
    claude)
      # The knob IS honored on this branch (BRAIN-001a): WORKER_MODEL pins the claude
      # model too, default claude-haiku-5-5. BRAIN-003: an explicit probe model wins.
      if [[ -n "$model_override" ]]; then
        model="$model_override"
      else
        model="$(worker_model claude-haiku-5-5)"
      fi
      WORKER_MODEL_ID="$model"
      WORKER_ARGV=("${WORKER_CLAUDE_BIN:-$HOME/.local/bin/claude}" -p "$prompt"
            --model "$model"
            --max-turns "$max_turns"
            --output-format stream-json --verbose
            --dangerously-skip-permissions)
      ;;
    pi)
      # No default model: the model that ran must be recorded, so a nameless pi run is
      # refused here (never a "pi-default" stamp of unknown identity). BRAIN-003: an
      # explicit probe model satisfies the same rule without a saved knob.
      if [[ -n "$model_override" ]]; then
        model="$model_override"
      else
        model="$(worker_model "")"
        if [[ -z "$model" ]]; then
          printf 'worker_lib: WORKER_MODEL is not set — the model that ran must be recorded; set it on the Connections page\n' >&2
          return 64
        fi
      fi
      WORKER_MODEL_ID="$model"
      pi_bin="${WORKER_PI_BIN:-$(command -v pi || echo "$HOME/.pi/agent/bin/pi")}"
      # Guard/pace rails arrive via the repo adapter (-ne keeps discovery off so ONLY
      # that extension loads); -e builtin:mcp re-includes the built-in MCP support the
      # adapter's registered playwright/sqlite servers need (--approve trusts
      # project-local files for THIS run only, so a headless pi -p can load them).
      # The worker gets an EMPTY pi of its own (PI_CODING_AGENT_DIR = a fresh temp dir):
      # no personal MCP servers, skills, extensions, prompts or stored logins from the
      # person at the keyboard. Credentials come from the product's key store as
      # environment variables (ZAI_API_KEY, OPENROUTER_API_KEY, …), which pi's built-in
      # providers read. Nothing is kept: no session file, the temp dir is removed.
      WORKER_AGENT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/jobapply-pi.XXXXXX")"
      export PI_CODING_AGENT_DIR="$WORKER_AGENT_DIR"
      WORKER_ARGV=("$pi_bin" -p "$prompt" --model "$model" --no-session
            --approve -ne -ns -np --no-themes
            -e "$WORKER_LIB_DIR/../.pi/extensions/jobapply-guard.ts"
            -e builtin:mcp)
      # The CV builder skill lives with the user's data when a data root is set, else
      # with the repo checkout.
      skill_dir="${JOBAPPLY_DATA:-$WORKER_LIB_DIR/..}/.claude/skills/cv-builder"
      [[ -d "$skill_dir" ]] && WORKER_ARGV+=(--skill "$skill_dir")
      ;;
  esac
  return 0
}

invoke_worker() {
  # $1 = prompt, $2 = max turns (claude branch only; pi has no turn cap — its "final
  # message with no tool call ends the run" contract plays the same role).
  local prompt="$1" max_turns="$2"
  local worker rc

  worker="$(worker_name)" || return $?

  # BRAIN-001c: before any launch — both branches below — the user's stored keys go
  # into the environment the worker inherits.
  _load_user_keys

  # BRAIN-003: the argv build lives in _worker_argv (shared with probe_worker); the
  # identity stamps stay HERE — they book real rounds, probes are never recorded.
  _worker_argv "$worker" "$prompt" "$max_turns" || return $?
  export JOBAPPLY_WORKER="$worker"
  export JOBAPPLY_WORKER_MODEL="$WORKER_MODEL_ID"

  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    printf '%s\n' "${WORKER_ARGV[@]}"
    # BRAIN-003 polish: nothing is launched on a dry run, so the pi sandbox dir
    # _worker_argv made is removed here too, exactly as probe_worker's dry-run
    # branch does — a dry run leaves no jobapply-pi.* dir behind.
    [[ -n "${WORKER_AGENT_DIR:-}" ]] && rm -rf "$WORKER_AGENT_DIR"
    return 0
  fi
  if [[ -n "${WORKER_AGENT_DIR:-}" ]]; then
    "${WORKER_ARGV[@]}"
    rc=$?
    rm -rf "$WORKER_AGENT_DIR"
    return $rc
  fi
  "${WORKER_ARGV[@]}"
}

# BRAIN-003: probe_worker — ONE real call that decides whether the chosen intelligence
# answers; the routine runs it before every round (run_scheduled.sh STEP 0a,
# apply_one.sh) so a round never opens LinkedIn for a brain that cannot be reached.
# Arguments are OPTIONAL overrides of the knobs (brief B1): [worker] (claude|pi)
# and/or [model], so one provider can be tested before it is saved as the choice; no
# argument means the saved knobs decide. Same refusals as invoke_worker (rc 64, the usual stderr line, nothing launched),
# then _load_user_keys exactly the same way (the user's stored keys ride in the
# environment), then byte-for-byte the argv invoke_worker builds — under
# timeout|gtimeout (claude 60s, pi 90s) when one is on PATH, else without. NOTHING
# from the harness passes through: its stdout/stderr go to temp files, removed on
# every path like the pi agent dir. In a real run exactly ONE stdout line:
#   rc 0  "[probe] <worker>/<model> answered: <reply, first 80 chars>" — the harness
#         exited 0 AND the reply contains "ok" (case-insensitive)
#   rc 65 "[probe] FAILED (<worker>/<model>): <reason, <=200 chars>" — the harness
#         exit code (or the timeout) and the last non-empty stderr line; exit 0
#         without "ok" says so and shows the reply
# The reply is pi's stdout as-is; claude's stream-json's LAST result event's "result"
# field (the same read run_scheduled.sh STEP 3 makes on a round trace), falling back
# to the raw stdout when no such event. Newlines collapse to spaces. Never a key:
# every non-empty loaded key VALUE in the reply/reason text is replaced by the
# literal <key> BEFORE the line is printed (and truncation happens after the scrub).
# Never the environment: no stamp, no cost row.
probe_worker() {
  # BRAIN-003 overrides (brief B1): $1 = worker (claude|pi), $2 = model — each
  # optional, each overriding the knobs file. Defaulted so a caller passing no
  # arguments cannot trip set -u.
  local worker="${1:-}" model_override="${2:-}"
  local rc reply="" reason="" model timeout_bin out_file err_file secs line last_err kn kv

  # A model without a worker, or a third argument: one usage line, rc 64, nothing
  # launched. No arguments at all: the saved knobs decide exactly as before.
  if [[ -n "${3:-}" || ( -z "$worker" && -n "$model_override" ) ]]; then
    printf 'worker_lib: usage: worker_lib.sh probe [worker] [model]\n' >&2
    return 64
  fi
  if [[ -n "$worker" ]]; then
    # Explicit worker: only claude|pi, with the SAME refusal line worker_name prints.
    case "$worker" in
      claude|pi) : ;;
      *)
        _refuse_unknown_worker "$worker"
        return 64
        ;;
    esac
  else
    worker="$(worker_name)" || return $?
  fi
  _load_user_keys
  # The 4th argument is the model override (empty = the knob — the argv stays
  # byte-for-byte the invoke_worker one); WORKER_MODEL_ID is what the line reports.
  _worker_argv "$worker" "Reply with exactly: ok" 1 "${model_override:-}" || return $?
  model="$WORKER_MODEL_ID"

  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    printf 'probe-argv:\n'
    printf '%s\n' "${WORKER_ARGV[@]}"
    [[ -n "$WORKER_AGENT_DIR" ]] && rm -rf "$WORKER_AGENT_DIR"
    return 0
  fi

  out_file="$(mktemp "${TMPDIR:-/tmp}/jobapply-probe.XXXXXX")" || {
    printf '[probe] FAILED (%s/%s): could not create a temp output file\n' "$worker" "$model"
    [[ -n "$WORKER_AGENT_DIR" ]] && rm -rf "$WORKER_AGENT_DIR"
    return 65
  }
  err_file="$(mktemp "${TMPDIR:-/tmp}/jobapply-probe.XXXXXX")" || {
    printf '[probe] FAILED (%s/%s): could not create a temp output file\n' "$worker" "$model"
    rm -f "$out_file"
    [[ -n "$WORKER_AGENT_DIR" ]] && rm -rf "$WORKER_AGENT_DIR"
    return 65
  }

  # A probe must never hang a round's start: cap it when a timeout binary exists
  # (macOS coreutils ships gtimeout; the plain "timeout" is the usual Linux name).
  secs=60
  [[ "$worker" == "pi" ]] && secs=90
  timeout_bin="$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || true)"
  rc=0
  if [[ -n "$timeout_bin" ]]; then
    "$timeout_bin" "$secs" "${WORKER_ARGV[@]}" </dev/null >"$out_file" 2>"$err_file" || rc=$?
  else
    "${WORKER_ARGV[@]}" </dev/null >"$out_file" 2>"$err_file" || rc=$?
  fi

  # The reply (BRAIN-003): pi's stdout; claude's LAST stream-json result event's
  # "result" field, raw stdout as fallback — the same read run_scheduled.sh STEP 3
  # makes. Newlines collapse to spaces for the one-line report.
  reply="$(<"$out_file")"
  if [[ "$worker" == "claude" ]]; then
    reply="$(python3 -c '
import json, sys
res = None
with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
    for line in fh:
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            res = ev
if res is None:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
        sys.stdout.write(fh.read())
else:
    sys.stdout.write(res.get("result") or "")
' "$out_file")" || reply=""
  fi
  reply="${reply//$'\n'/ }"

  if [[ $rc -eq 0 ]] && printf '%s' "$reply" | grep -qi 'ok'; then
    # BRAIN-003: never a key on the answered line. Every non-empty loaded key VALUE
    # found in the text becomes the literal <key>; names come from WORKER_KEY_NAMES
    # (filled by _load_user_keys), values are read from the environment by indirect
    # expansion, and the quoted pattern matches literally. bash 3.2: guard the EMPTY
    # array — "${arr[@]}" under set -u is an "unbound variable" error.
    if [[ ${#WORKER_KEY_NAMES[@]} -gt 0 ]]; then
      for kn in "${WORKER_KEY_NAMES[@]}"; do
        kv="${!kn}"            # indirect expansion, bash 3.2
        [[ -n "$kv" ]] || continue
        reply="${reply//"$kv"/<key>}"   # quoted pattern = literal match
        reason="${reason//"$kv"/<key>}"
      done
    fi
    printf '[probe] %s/%s answered: %s\n' "$worker" "$model" "${reply:0:80}"
    rm -f "$out_file" "$err_file"
    [[ -n "$WORKER_AGENT_DIR" ]] && rm -rf "$WORKER_AGENT_DIR"
    return 0
  fi

  if [[ $rc -eq 0 ]]; then
    # The harness ran fine and said something else — show what it said instead.
    reason="harness exit code 0 — reply did not contain ok — ${reply:0:80}"
  else
    reason="harness exit code $rc"
    if [[ -n "$timeout_bin" && $rc -eq 124 ]]; then
      reason="timed out after ${secs}s"
    fi
    # The last non-empty stderr line names the failure (read loop, not a pipe: no
    # subshell, and a missing trailing newline still counts). Empty stderr says so.
    last_err=""
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ -n "$line" ]] && last_err="$line"
    done < "$err_file"
    [[ -n "$last_err" ]] || last_err="no stderr"
    reason="${reason} — ${last_err}"
  fi
  # BRAIN-003: the same scrub on the FAILED line — it carries the harness's stderr,
  # and a key can surface there; truncation to 200 chars happens only AFTER it.
  if [[ ${#WORKER_KEY_NAMES[@]} -gt 0 ]]; then
    for kn in "${WORKER_KEY_NAMES[@]}"; do
      kv="${!kn}"            # indirect expansion, bash 3.2
      [[ -n "$kv" ]] || continue
      reply="${reply//"$kv"/<key>}"   # quoted pattern = literal match
      reason="${reason//"$kv"/<key>}"
    done
  fi
  printf '[probe] FAILED (%s/%s): %s\n' "$worker" "$model" "${reason:0:200}"
  rm -f "$out_file" "$err_file"
  [[ -n "$WORKER_AGENT_DIR" ]] && rm -rf "$WORKER_AGENT_DIR"
  return 65
}

# ------------------------------------------------------------------------------
# Sub-command (BRAIN-003) — EXECUTED, not sourced: `bash worker_lib.sh probe` is how
# the routine checks the chosen intelligence before every round. The guard keeps this
# block dead when the file is sourced, so sourcing stays a pure library.
# ------------------------------------------------------------------------------
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  case "${1:-}" in
    probe)
      probe_worker "${@:2}"
      exit $?
      ;;
    "")
      exit 0   # executed with no argument: nothing to do
      ;;
    *)
      printf 'usage: worker_lib.sh probe [worker] [model] — one real call that decides whether the chosen intelligence answers (rc 0 answered, 65 failed, 64 refused)\n' >&2
      exit 64
      ;;
  esac
fi
