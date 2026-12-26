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
#                           A round's pi worker runs --mode json (STREAM-001 Stage A):
#                           pi's JSON event stream streams to stdout, so the trace
#                           grows live and carries per-call usage and cost; summary
#                           and cost are read back through
#                           claude_applicator/trace_result.py (both dialects). The
#                           probe stays text mode (no --mode). STREAM-001 P1: a
#                           round's pi stdout passes through trace_filter.py before
#                           it reaches the caller's trace file (keeps session, user
#                           + assistant message_end, tool_execution_start/end and
#                           unknown types; drops deltas and replays; trims long
#                           strings; adds seen_at) — rc is pi's own, read from
#                           PIPESTATUS[0] right after the pipe; stderr is not piped;
#                           JOBAPPLY_TRACE_FILTER=0 writes the raw stream.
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
#   probe_tools_worker      SYSCHECK-001: ONE real call that asks the chosen brain
#                           to NAME the MCP tools it can call — fixed prompt "TOOL
#                           CHECK ONLY. Do not call any tool. Reply with one line:
#                           the comma-separated names of every tool you can call
#                           that starts with mcp__ (or NONE)." — and checks the six
#                           names a round depends on (mcp__playwright__browser_navigate,
#                           -snapshot, -click, -type; mcp__sqlite__read_query,
#                           -write_query) against the reply. TL-013 taught it: a
#                           green text probe says nothing about tools. The SAME
#                           shared machinery as probe_worker (same overrides, same
#                           key loading, the byte-for-byte invoke_worker argv, the
#                           same timeout cap, the same refusals, the same scrub) —
#                           with ONE addition: the claude branch launches from the
#                           engine dir (WORKER_LIB_DIR), because claude reads its
#                           project MCP config (.mcp.json) from its working
#                           directory and that is where the rounds run; pi
#                           registers the same servers from the JOBAPPLY_*
#                           environment (absolute paths), so its cwd stays the
#                           caller's. EXACTLY ONE stdout line in a real run:
#                           "[probe-tools] <worker>/<model> sees the tools: ok
#                           (browser <n>, database <m>)" rc 0 (n/m = how many
#                           playwright/sqlite tools the brain listed), or
#                           "[probe-tools] FAILED (<worker>/<model>): missing
#                           <comma-separated names>" rc 1 (a NONE reply lands here
#                           with all six missing), or the probe's FAILED wording
#                           ("[probe-tools] FAILED (...): harness exit code N —
#                           <last stderr line>" / "timed out after <secs>s") rc 65
#                           when the harness itself failed — no tool verdict exists
#                           then. The CALLER exports what a round exports:
#                           JOBAPPLY_DATA (the sqlite --db-path the worker sees)
#                           and JOBAPPLY_CDP_PORT. Never a stamp, never a key on
#                           the line, temp files removed on EVERY path.
#   text_worker [worker] [model]
#                         ONEAI-001 / WRITER-001 (2026-12-10): ONE tool-less TEXT call
#                         with the SAVED brain — the same knobs a round reads, resolved
#                         fresh the same way (run_config under the data root); optional
#                         [worker] [model] override with the SAME argument rules as
#                         probe-tools (tests, and testing one provider). The prompt
#                         arrives on STDIN (a writer prompt runs to ~40 KB; pi prepends
#                         piped stdin to the first prompt and claude -p reads it, so no
#                         prompt text ever rides the command line) and the model's
#                         plain reply text is ALL of stdout; rc 0 = answered (non-empty
#                         reply). ONEAI-001 (2026-12-10, usage split): the pi branch
#                         runs --mode json — its stdout is the JSON event stream, the
#                         reply is the LAST assistant message_end's text (a plain-text
#                         stdout still reads as the reply, so fake/odd harnesses keep
#                         working) — and the claude branch keeps --output-format json;
#                         BOTH dialects' token usage is parsed the same way app/lib/
#                         usage.py reads traces and ONE line lands in the TEXT USAGE
#                         FILE per successful call: {"at": local ISO, "part": the
#                         WORKER_LIB_TEXT_PART tag (default "text"; the writer sets
#                         "writer"), "worker": claude|pi, "model": the id that ran,
#                         "input", "output", "cache_read", "cache_create",
#                         "cost_usd"} — never a prompt, never a reply; a failure to
#                         record is at most one stderr note and NEVER fails the call
#                         (rc stays 0); a call with no parseable usage records nothing.
#                         A failure prints ONE scrubbed line on STDERR —
#                         "[text] FAILED (<worker>/<model>): <reason, <=200 chars>" —
#                         with rc 65 (the harness failed, timed out, answered empty,
#                         or the PROVIDER refused: since 2026-12-11 the reply readers
#                         pass the provider's words on — pi: the last assistant
#                         message_end's stopReason, "pi <stopReason>: <errorMessage>"
#                         for error/aborted and "pi length: …" for a cut-off answer;
#                         claude: "claude is_error (<subtype>): <provider text>" —
#                         the app maps 402/429/insufficient/quota/billing to
#                         no_credit) or the existing refusals rc 64 (unknown WORKER,
#                         pi without WORKER_MODEL, bad arguments); stdout stays empty
#                         on every failure. Bounded by WORKER_LIB_TEXT_TIMEOUT seconds
#                         (default 180) with write.sh's proven poll-then-kill watcher
#                         (harness stdout/stderr on temp files, the watcher's whole job
#                         redirected to /dev/null, 1 s kill -0 polls, then kill -9 the
#                         process and its direct children) so no orphan holds the
#                         caller's pipe past the cap. Keys ride in the environment
#                         (_load_user_keys, never printed; every key VALUE scrubbed
#                         from the failure line like the probes). pi branch: a fresh
#                         temporary PI_CODING_AGENT_DIR (removed on every path), NO
#                         tools (--no-tools), NO MCP (--no-mcp), NO extensions (-ne),
#                         skills (-ns), prompt templates (-np), context files (-nc),
#                         themes (--no-themes), no session, --mode json (usage split:
#                         the reply is parsed from the event stream), no
#                         --skill, launched from a fresh temp cwd OUTSIDE the repo —
#                         never the guard extension, never builtin:mcp (a text call
#                         needs no rails: there is nothing to guard). claude branch:
#                         `claude -p --model <model> --output-format json --tools ""
#                         from the same kind of fresh temp cwd (never the engine dir:
#                         claude would discover its .mcp.json there), reply = the
#                         envelope's .result (is_error → failure). NOT stamped (no
#                         JOBAPPLY_WORKER export — probes' rule) and never recorded as
#                         a round. Sets TEXT_IDENTITY ("<worker>/<model>") once the
#                         argv is built, so an IN-PROCESS caller (writer/write.sh
#                         sources this library and calls text_worker with redirections,
#                         not in a command subshell) can name what actually answered.
#                         WORKER_LIB_DRY_RUN=1 prints "text-argv:" then the tokens,
#                         rc 0, nothing launched, the sandbox dir removed.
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
#   WORKER_LIB_TEXT_TIMEOUT  text_worker's cap in seconds (default 180)
#   WORKER_LIB_TEXT_PART     text_worker's usage-record "part" tag (default "text";
#                         write.sh exports "writer" — the usage split by part)
#   WORKER_LIB_TEXT_USAGE_FILE  the text usage ndjson file outright (test override;
#                         default <data root>/output/text_usage.ndjson, else the
#                         engine dir's output/ when no data root is set)
#   WORKER_LIB_DRY_RUN=1  print the argv (one token per line) instead of executing
#                         (probe_worker prints "probe-argv:" first, then the tokens)
#   JOBAPPLY_TRACE_FILTER=0  a round's pi stdout skips trace_filter.py — the raw
#                         event stream goes to the trace file as-is (tests and
#                         emergencies only)
#
# Sub-command (run EXECUTED — `bash worker_lib.sh probe`, the way the routine calls
# it — never sourced; the guard at the bottom keeps sourcing a pure library):
#   probe [worker] [model]  run probe_worker and exit with its rc (BRAIN-003). No
#                         argument: the saved knobs decide. With arguments the knobs
#                         are overridden (worker: claude|pi, else the unknown-WORKER
#                         refusal, rc 64; model: replaces WORKER_MODEL). A model
#                         without a worker, or a third argument: one usage line, rc
#                         64. Unknown sub-command: one usage line, rc 64.
#   probe-tools [worker] [model]  SYSCHECK-001: run probe_tools_worker and exit with
#                         its rc — the same argument rules as probe (no argument:
#                         the saved knobs decide; arguments override). rc 0 = the
#                         brain SEES the six MCP tools a round needs; rc 1 = tool
#                         names missing; rc 65 = the harness failed (the probe's
#                         FAILED wording); rc 64 = refusal, nothing launched. The
#                         caller must export JOBAPPLY_DATA and JOBAPPLY_CDP_PORT
#                         exactly like a round; the sub-command itself supplies the
#                         engine-dir cwd the claude branch needs for .mcp.json.
#   text [worker] [model]  ONEAI-001: run text_worker and exit with its rc — the SAME
#                         argument rules as probe-tools (no argument: the saved knobs
#                         decide; arguments override). The PROMPT is read from STDIN
#                         (pipe it in; the sub-command does not redirect stdin) and
#                         the reply is ALL of stdout. rc 0 = answered, rc 65 = the
#                         harness failed/timed out/answered empty/the provider
#                         refused (the [text] FAILED line lands on stderr — since
#                         2026-12-11 it carries the provider's own words: pi
#                         stopReason error/aborted/length, claude is_error + its
#                         text field), rc 64 = refusal, nothing launched.
#                         This is the writer's model call (WRITER-001 b): one AI per
#                         user for every part — the writer runs whatever the round
#                         runs, never a hard-coded CLI.
#
# LIVE-002 item 3 (owner, 2026-12-13: "wait for 2 or 3 retries from any provider if
# they are not coming back, and let's know why"):
#   worker_provider_failure <trace_file>
#                         Read ONE finished worker trace and decide whether the run
#                         ENDED because the AI provider failed. Prints EXACTLY ONE
#                         line "<kind>\t<plain reason>" then (a TAB separates the two
#                         fields — split on the first), prints NOTHING otherwise; rc 0
#                         BOTH ways (a missing/empty/unreadable file is "not a provider
#                         end", never an error). The plain reason is one English line
#                         with the provider's name — "Z.ai rate limit (429)" — never a
#                         key (loaded key values scrub to <key> like every probe line)
#                         and never a full error body (a ≤60-char code/phrase only).
#                         Kinds — auth is the NOT-retryable one, the wrapper may wait
#                         and retry on the other five:
#                           no_credit     explicit billing / balance errors (including Z.ai 1113)
#                           rate_limit    other 429, Z.ai code 1302/1303-style, "rate limit"
#                           overloaded    529 / "overloaded"
#                           server_error  5xx / server-error words; ALSO the bucket for
#                                         a provider error whose words match nothing
#                                         else — an ended run must say why even when
#                                         the message is new to us
#                           timeout       provider-side timeouts ("timed out",
#                                         ETIMEDOUT)
#                           network       connection refused/reset, DNS (ECONNREFUSED,
#                                         ENOTFOUND, getaddrinfo, fetch failed, …)
#                           auth          401/403, invalid/expired key or login
#                         "Ended because" is keyed on the LAST events, so an early
#                         error the harness's own retry recovered from never counts:
#                         pi (a --mode json event stream) — the LAST assistant
#                         message_end decides; stopReason "error" + its errorMessage
#                         means pi's auto_retry (3 attempts by default) gave up and
#                         the run ended on the provider; a later toolUse/stop
#                         message_end (the retry succeeded) means it did not;
#                         stopReason "aborted" is the user, never the provider.
#                         claude (stream-json) — the LAST result event decides;
#                         is_error / an error_* subtype means the run ended on it
#                         (error_max_turns is the turn cap, not the provider; subtype
#                         success or a stream with no result event at all means not).
#                         neither (raw text — a probe's captured stdout/stderr, an old
#                         print-mode trace) — the LAST provider-error pattern in the
#                         text decides.
#                         The probes reuse this classifier (see _probe_fail_line): a
#                         probe whose captured output shows a provider end prefixes
#                         its FAILED reason with "[<kind>] " so the wrapper can retry
#                         the probe on the same rule — the capture temp files are gone
#                         once the one line has printed, so the kind must travel on it.
#
# Tests: app/tests/test_worker_lib.py (runs this library under WORKER_LIB_DRY_RUN=1;
# the probe cases use fake binaries — never a real claude or pi).
# Pi rails: the pi branch loads .pi/extensions/jobapply-guard.ts — the same armed
# guard_hook.py brains Claude gets (it only enforces when the wrapper exported
# JOBAPPLY_GUARD=1, exactly like the Claude wiring), and that extension registers the
# playwright/sqlite MCP servers from the JOBAPPLY_* environment, so nothing is
# hard-coded per user. A round's pi worker runs --mode json (STREAM-001 Stage A):
# pi's JSON event stream (pi docs, docs/json.md) streams to stdout, so the trace
# grows live and carries per-call usage and cost; the wrappers read summary and
# cost through claude_applicator/trace_result.py (both dialects). The probe stays
# text mode. STREAM-001 P1: a round's pi stdout is piped through trace_filter.py
# before it reaches the caller's trace file (keeps session, user + assistant
# message_end, tool_execution_start/end, unknown types; drops deltas and replays;
# trims long strings; adds seen_at); rc is pi's own via PIPESTATUS, and
# JOBAPPLY_TRACE_FILTER=0 writes the raw stream.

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

# worker_pi_catalog <pi dir> — MODELS-001: hand the run's empty pi the model details the app
# downloaded (app/lib/model_list.py), so a model newer than the installed pi is known with its
# price and limits. Names and numbers only. Missing or broken = pi's built-in list, as before.
worker_pi_catalog() {
  local src="${JOBAPPLY_DATA:-$WORKER_LIB_DIR/..}/app/pi_models.json"
  if [[ -s "$src" ]]; then
    cp "$src" "$1/models-store.json" 2>/dev/null || true
  fi
  return 0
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
    # ONEAI-001 (2026-12-10): Claude by API key — the "claude" provider's api_key
    # method runs through pi with the Anthropic provider (model `anthropic/<model>`),
    # and pi's anthropic catalog reads ANTHROPIC_API_KEY. The stored `anthropic`
    # entry is the same store the app writes (keys.json); the Claude LOGIN method
    # uses no key at all (the CLI's own login), so this mapping only ever fires when
    # the user picked api_key and stored the key.
    ("anthropic", ("ANTHROPIC_API_KEY",)),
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
  # BROWSER-002 (TL-016): the bring-to-front init-page script for the Playwright MCP
  # server — a click times out whenever the tab the tool drives is hidden. The same
  # env var feeds BOTH branches: the ${JOBAPPLY_INIT_PAGE:-...} token in .mcp.json
  # (the claude branch, expanded from the environment) and the pi guard extension
  # (rails). Absolute, so neither branch depends on its cwd; an override set by the
  # caller wins (the self-test fails the round if the file is missing).
  # ANY-USER-001: a run that is not explicitly live gets browser_prepare_init.js, which also
  # stops the final Submit inside the page. Decided at EVERY launch — our own two files never
  # count as a caller's override, because an earlier probe in this shell exported one.
  case "${JOBAPPLY_INIT_PAGE:-}" in
    ""|"$WORKER_LIB_DIR/browser_front_init.js"|"$WORKER_LIB_DIR/browser_prepare_init.js")
      if [[ "$(worker_knob MODE)" == "live" || -n "${JOBAPPLY_APPROVED_JOB:-}" ]]; then
        JOBAPPLY_INIT_PAGE="$WORKER_LIB_DIR/browser_front_init.js"
      else
        JOBAPPLY_INIT_PAGE="$WORKER_LIB_DIR/browser_prepare_init.js"
      fi ;;
  esac
  export JOBAPPLY_INIT_PAGE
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
      worker_pi_catalog "$WORKER_AGENT_DIR"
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
  # STREAM-001 Stage A: a round's pi worker streams its trace live — pi runs with
  # --mode json, its JSON event stream on stdout (per-call usage and cost included,
  # read back by trace_result.py in both dialects). Rounds only: probe_worker keeps
  # the _worker_argv pi branch untouched and reads the stdout as plain text, so the
  # probe stays in pi's default text mode (no --mode in its argv).
  if [[ "$worker" == "pi" ]]; then
    WORKER_ARGV+=(--mode json)
  fi
  export JOBAPPLY_WORKER="$worker"
  export JOBAPPLY_WORKER_MODEL="$WORKER_MODEL_ID"

  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    printf '%s\n' "${WORKER_ARGV[@]}"
    # STREAM-001 P1: name the filter a real pi round would pipe its stdout through
    # (the last line, after the argv; absent when the filter is off or python3 is
    # missing — the same condition the real run below uses). probe_worker's dry run
    # never prints it (its output must not change).
    if [[ "$worker" == "pi" && "${JOBAPPLY_TRACE_FILTER:-1}" != "0" ]] && command -v python3 >/dev/null 2>&1; then
      printf 'trace-filter: %s\n' "$WORKER_LIB_DIR/trace_filter.py"
    fi
    # BRAIN-003 polish: nothing is launched on a dry run, so the pi sandbox dir
    # _worker_argv made is removed here too, exactly as probe_worker's dry-run
    # branch does — a dry run leaves no jobapply-pi.* dir behind.
    [[ -n "${WORKER_AGENT_DIR:-}" ]] && rm -rf "$WORKER_AGENT_DIR"
    return 0
  fi
  if [[ -n "${WORKER_AGENT_DIR:-}" ]]; then
    # STREAM-001 P1: a pi round's stdout is piped through trace_filter.py before it
    # reaches the caller's trace file (only the ~5% of events the readers use
    # survive). stderr is NOT piped — it still reaches the caller's stderr — and
    # the return code stays pi's own: PIPESTATUS[0] is read on the line right
    # after the pipeline, nothing in between. JOBAPPLY_TRACE_FILTER=0 or a missing
    # python3 runs the raw launch instead. The claude branch is unchanged.
    if [[ "$worker" == "pi" && "${JOBAPPLY_TRACE_FILTER:-1}" != "0" ]] && command -v python3 >/dev/null 2>&1; then
      "${WORKER_ARGV[@]}" | python3 "$WORKER_LIB_DIR/trace_filter.py"
      rc=${PIPESTATUS[0]}
    else
      "${WORKER_ARGV[@]}"
      rc=$?
    fi
    rm -rf "$WORKER_AGENT_DIR"
    return $rc
  fi
  "${WORKER_ARGV[@]}"
}

# ------------------------------------------------------------------------------
# Shared probe machinery (BRAIN-003 + SYSCHECK-001): probe_worker and
# probe_tools_worker run the SAME argv ONCE and read the reply back. These helpers
# own everything the two probes share; the VERDICT — which line a probe prints,
# with which rc — stays with each probe.
#
# Globals the caller sets: PROBE_WORKER (claude|pi), PROBE_ENGINE_CWD (1 = launch
# from the engine dir, what a round does — the claude branch reads its project MCP
# config .mcp.json from its working directory, and the rounds run there),
# WORKER_KEY_NAMES (via _load_user_keys). _worker_argv must have built
# WORKER_ARGV / WORKER_AGENT_DIR / WORKER_MODEL_ID.
#
# BRAIN-003: the probe's fixed prompt — one word, the cheapest possible proof the
# chosen intelligence answers at all.
PROBE_OK_PROMPT="Reply with exactly: ok"
# SYSCHECK-001: probe-tools' fixed prompt, and the six tool names a round cannot
# run without. TL-013: the sqlite server died on an unpinned transitive
# dependency (uvx pulled pydantic 2.14; mcp 1.6.0 cannot import it) while the
# text probe stayed green — a probe that never asks for tool NAMES cannot see
# that the database tool is gone.
PROBE_TOOLS_PROMPT="TOOL CHECK ONLY. Do not call any tool. Reply with one line: the comma-separated names of every tool you can call that starts with mcp__ (or NONE)."
PROBE_TOOLS_REQUIRED="mcp__playwright__browser_navigate mcp__playwright__browser_snapshot mcp__playwright__browser_click mcp__playwright__browser_type mcp__sqlite__read_query mcp__sqlite__write_query"

# Shared probe argument checks: $1 = worker argument, $2 = model argument,
# $3 = third argument, $4 = this probe's usage line. A model without a worker, or
# a third argument: one usage line, rc 64, nothing launched. An explicit worker:
# only claude|pi, with the SAME refusal line worker_name prints.
_probe_check_args() {
  if [[ -n "${3:-}" || ( -z "$1" && -n "$2" ) ]]; then
    printf '%s\n' "$4" >&2
    return 64
  fi
  if [[ -n "$1" ]]; then
    case "$1" in
      claude|pi) : ;;
      *)
        _refuse_unknown_worker "$1"
        return 64
        ;;
    esac
  fi
  return 0
}

# The shared dry run (WORKER_LIB_DRY_RUN=1): probe-argv: then the tokens, rc 0,
# nothing launched — and the pi sandbox dir _worker_argv made is removed, exactly
# like invoke_worker's dry-run branch (the dry-run leak, LEARNINGS 2026-11-29).
_probe_dry_run() {
  printf 'probe-argv:\n'
  printf '%s\n' "${WORKER_ARGV[@]}"
  [[ -n "$WORKER_AGENT_DIR" ]] && rm -rf "$WORKER_AGENT_DIR"
  return 0
}

# Run what WORKER_ARGV holds and capture the reply. NOTHING passes through: the
# harness stdout/stderr go to jobapply-probe.* temp files (the CALLER removes them
# via _probe_cleanup on EVERY path), under timeout|gtimeout (claude 60s, pi 90s)
# when one is on PATH, else without — the same cap style as BRAIN-003. When
# PROBE_ENGINE_CWD=1 the harness launches from the engine dir ($WORKER_LIB_DIR) in
# a subshell — the capture files are mktemp'd under TMPDIR (absolute paths), so
# the cwd change cannot move them. Sets PROBE_RC (the harness exit code),
# PROBE_REPLY (pi's stdout; claude's LAST stream-json result event's "result"
# field — the same read run_scheduled.sh STEP 3 makes — with the raw stdout as
# fallback; newlines collapsed to spaces), PROBE_SECS, PROBE_TIMEOUT_BIN,
# PROBE_OUT_FILE, PROBE_ERR_FILE. Returns 0 with the harness run, 1 when a temp
# file could not be created (the caller prints its own FAILED line for that).
_probe_execute() {
  local rc=0
  PROBE_REPLY=""
  PROBE_OUT_FILE=""
  PROBE_ERR_FILE=""
  PROBE_OUT_FILE="$(mktemp "${TMPDIR:-/tmp}/jobapply-probe.XXXXXX")" || return 1
  PROBE_ERR_FILE="$(mktemp "${TMPDIR:-/tmp}/jobapply-probe.XXXXXX")" || {
    rm -f "$PROBE_OUT_FILE"
    PROBE_OUT_FILE=""
    return 1
  }
  PROBE_SECS=60
  [[ "${PROBE_WORKER:-}" == "pi" ]] && PROBE_SECS=90
  PROBE_TIMEOUT_BIN="$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || true)"
  rc=0
  if [[ -n "$PROBE_TIMEOUT_BIN" ]]; then
    if [[ "${PROBE_ENGINE_CWD:-0}" == "1" ]]; then
      ( cd "$WORKER_LIB_DIR" && "$PROBE_TIMEOUT_BIN" "$PROBE_SECS" "${WORKER_ARGV[@]}" </dev/null >"$PROBE_OUT_FILE" 2>"$PROBE_ERR_FILE" ) || rc=$?
    else
      "$PROBE_TIMEOUT_BIN" "$PROBE_SECS" "${WORKER_ARGV[@]}" </dev/null >"$PROBE_OUT_FILE" 2>"$PROBE_ERR_FILE" || rc=$?
    fi
  else
    if [[ "${PROBE_ENGINE_CWD:-0}" == "1" ]]; then
      ( cd "$WORKER_LIB_DIR" && "${WORKER_ARGV[@]}" </dev/null >"$PROBE_OUT_FILE" 2>"$PROBE_ERR_FILE" ) || rc=$?
    else
      "${WORKER_ARGV[@]}" </dev/null >"$PROBE_OUT_FILE" 2>"$PROBE_ERR_FILE" || rc=$?
    fi
  fi
  PROBE_RC=$rc
  # The reply: pi's stdout; claude's LAST stream-json result event's "result"
  # field, raw stdout as fallback. Newlines collapse to spaces for the one-line
  # report.
  PROBE_REPLY="$(<"$PROBE_OUT_FILE")"
  if [[ "${PROBE_WORKER:-}" == "claude" ]]; then
    PROBE_REPLY="$(python3 -c '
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
' "$PROBE_OUT_FILE")" || PROBE_REPLY=""
  fi
  PROBE_REPLY="${PROBE_REPLY//$'\n'/ }"
  return 0
}

# Remove the probe's temp files and the pi sandbox dir — on EVERY path.
_probe_cleanup() {
  [[ -n "${PROBE_OUT_FILE:-}" ]] && rm -f "$PROBE_OUT_FILE"
  [[ -n "${PROBE_ERR_FILE:-}" ]] && rm -f "$PROBE_ERR_FILE"
  [[ -n "${WORKER_AGENT_DIR:-}" ]] && rm -rf "$WORKER_AGENT_DIR"
  return 0
}

# BRAIN-003: never a key on a probe line. Replace every non-empty loaded key VALUE
# in $1 with the literal <key>; the result travels in the global _probe_scrubbed
# (bash 3.2: no namerefs). Names come from WORKER_KEY_NAMES (filled by
# _load_user_keys), values are read from the environment by indirect expansion,
# and the quoted pattern matches literally.
_probe_scrub() {
  local kn kv
  _probe_scrubbed="$1"
  [[ ${#WORKER_KEY_NAMES[@]} -gt 0 ]] || return 0
  for kn in "${WORKER_KEY_NAMES[@]}"; do
    kv="${!kn}"            # indirect expansion, bash 3.2
    [[ -n "$kv" ]] || continue
    _probe_scrubbed="${_probe_scrubbed//"$kv"/<key>}"   # quoted pattern = literal match
  done
  return 0
}

# ------------------------------------------------------------------------------
# LIVE-002 item 3 (2026-12-13): provider-failure classification for one finished
# worker run. worker_provider_failure <trace_file> is the wrapper's read — the
# owner's rule being "wait for 2 or 3 retries from any provider if they are not
# coming back, and let's know why" — and the probes reuse the same classifier in
# _probe_fail_line. See the header's API block for the full contract: ONE line
# "<kind>\t<plain reason>" when the run ENDED on the provider, nothing otherwise,
# rc 0 both ways; kinds no_credit | rate_limit | overloaded | server_error | timeout | network
# | auth (auth NOT retryable); the LAST events decide, so a recovered retry never
# counts; keys scrub out, error bodies stay out.

# The python half of worker_provider_failure — kept at shell top level like the
# other heredocs (bash 3.2 mis-parses a heredoc nested inside a command
# substitution). Prints "<kind>\t<reason>" on stdout when the trace's LAST events
# say the run ended on the provider, prints nothing otherwise; rc 0 every way
# (missing/empty/unreadable file = not a provider end, never an error).
_provider_failure_py() {
  python3 - "$1" <<'PY'
import json
import re
import sys

try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
except OSError:
    raise SystemExit(0)

# pi's provider ids (pi 1.7+ catalog) -> the name a plain-English reason shows.
PROVIDER_NAMES = {
    "zai": "Z.ai",
    "zai-coding-cn": "Z.ai",
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "openrouter": "OpenRouter",
}

# pi `--mode json` event types (pi docs json.md — the same set obs_common.py reads).
PI_TYPES = frozenset((
    "session", "agent_start", "agent_end", "agent_settled", "turn_start",
    "turn_end", "message_start", "message_update", "message_end",
    "tool_execution_start", "tool_execution_update", "tool_execution_end",
    "queue_update", "entry_appended", "session_info_changed",
    "thinking_level_changed", "compaction_start", "compaction_end",
    "auto_retry_start", "auto_retry_end",
))

# The six kinds, each with its trigger patterns; LIST ORDER = PRIORITY when one
# message matches several (429 before the 5xx fallback, 401/403 before "api error").
CREDIT_ERROR = re.compile(
    r'\b402\b|"code"\s*:\s*"?1113\b|insufficient[_ ](?:balance|credits?|quota)'
    r'|out of credits?|credit balance is too low|no resource package|billing_hard_limit_reached'
    r'|credits? (?:depleted|exhausted)|\[no_credit\]', re.I)
PATTERNS = (
    ("no_credit", CREDIT_ERROR),
    ("auth", re.compile(
        r"\b40[13]\b|invalid[ _-]?(?:x-?api|api)[ _-]?key|unauthorized|"
        r"authentication[ _-]?(?:error|failed)|invalid_api_key|login expired|"
        r"expired login|permission[ _-]?(?:denied|error)|token expired", re.I)),
    ("rate_limit", re.compile(
        r"\b429\b|rate[ _-]?limit|too many requests|\"code\"\s*:\s*\"?130[23]", re.I)),
    ("overloaded", re.compile(r"\b529\b|overloaded", re.I)),
    ("server_error", re.compile(
        r"\b5\d\d\b|internal server error|service unavailable|bad gateway|"
        r"server error|api error", re.I)),
    ("timeout", re.compile(r"timed out|timeout|ETIMEDOUT", re.I)),
    # network LAST, but its SPECIFIC tokens first: a structured errno/DNS marker
    # anywhere beats a generic phrase earlier in the string ("fetch failed: …
    # ECONNREFUSED" reports the errno, not the wrapper phrase).
    ("network", re.compile(
        r"ECONNREFUSED|ECONNRESET|ECONNABORTED|ENOTFOUND|EAI_AGAIN|"
        r"getaddrinfo|socket hang up", re.I)),
    ("network", re.compile(
        r"connection refused|connection reset|connection closed|network error|"
        r"fetch failed|broken pipe", re.I)),
)

KIND_WORDS = {
    "no_credit": "out of credits",
    "auth": "auth error",
    "rate_limit": "rate limit",
    "overloaded": "overloaded",
    "server_error": "server error",
    "timeout": "timed out",
    "network": "network error",
}


def collapse(text):
    """One line, one space per gap — tabs and newlines never reach the output."""
    return " ".join(str(text).split())


def provider_name(pid):
    if isinstance(pid, str) and pid.strip():
        return PROVIDER_NAMES.get(pid.strip().lower(), pid.strip())
    return "AI provider"


def status_of(text):
    """A short status/code for the reason's parentheses — a 3-digit HTTP status
    (429, 529, 401/403, any 5xx) or a Z.ai 1302/1303-style code."""
    m = re.search(r"\b(429|529|40[13]|5\d\d)\b", text)
    if m:
        return m.group(1)
    m = re.search(r"130[23]", text)
    if m:
        return "code " + m.group(0)
    return None


def classify(text):
    """(kind, matched fragment) for one error string, or (None, '')."""
    text = collapse(text)
    for kind, pat in PATTERNS:
        m = pat.search(text)
        if m:
            return kind, collapse(m.group(0))
    return None, ""


def emit(kind, provider, detail):
    """ONE line: <kind>\t<plain reason>. The reason names the provider and keeps a
    short code/phrase at most (<=60 chars) — never the full error body. A detail
    that only repeats the kind's own words is dropped ("timed out (timed out)")."""
    words = KIND_WORDS[kind]
    base = "%s %s" % (provider_name(provider), words)
    detail = collapse(detail)
    if detail and words not in detail.lower():
        print("%s\t%s (%s)" % (kind, base, detail[:60]))
    else:
        print("%s\t%s" % (kind, base))


pi_end = None       # the LAST assistant message_end of a pi event stream
pi_seen = False
cl_result = None    # the LAST result event of a claude stream
cl_seen = False
for line in raw.splitlines():
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        ev = json.loads(line)
    except ValueError:
        continue
    if not isinstance(ev, dict):
        continue
    t = ev.get("type")
    if t in PI_TYPES:
        pi_seen = True
        if t == "message_end":
            m = ev.get("message")
            if isinstance(m, dict) and m.get("role") == "assistant":
                pi_end = m      # the last one wins — an earlier error that a later
                                # successful message disproves must never count
    elif t == "result":
        cl_seen = True
        cl_result = ev
    elif t in ("assistant", "user", "system"):
        cl_seen = True          # a claude stream (its result may be missing)

if pi_seen:
    # pi: the LAST assistant message_end decides. stopReason "error" = the model
    # call failed and pi gave up (its auto_retry — 3 attempts by default — was
    # exhausted), so the run ended because the provider failed. A later toolUse/
    # stop message_end (the retry succeeded) means it did not; "aborted" is the
    # user, never the provider. The provider's name rides on the message.
    if pi_end is None or pi_end.get("stopReason") != "error":
        raise SystemExit(0)
    msg = str(pi_end.get("errorMessage") or "")
    kind, frag = classify(msg)
    if kind is None:
        # Ended on a provider error whose words match nothing we know: still say
        # so — server_error is the retryable catch-all, the reason carries the
        # words (capped) so the next trace teaches us the pattern.
        emit("server_error", pi_end.get("provider"),
             collapse(msg)[:60] or "model call failed, no error message")
        raise SystemExit(0)
    emit(kind, pi_end.get("provider"), status_of(msg) or frag)
    raise SystemExit(0)

if cl_seen:
    # claude stream-json: the LAST result event decides. is_error / an error_*
    # subtype = the run ended on it; subtype success = clean or recovered. NO
    # result event at all (the harness died before one) is not a provider end
    # the trace can prove — nothing. error_max_turns is the turn cap, not the
    # provider. The provider here is the harness itself: "Claude".
    if cl_result is None:
        raise SystemExit(0)
    sub = str(cl_result.get("subtype") or "")
    if sub == "error_max_turns":
        raise SystemExit(0)
    if cl_result.get("is_error") is not True and not sub.startswith("error_"):
        raise SystemExit(0)
    detail = ""
    for field in ("result", "error", "errorMessage"):
        v = cl_result.get(field)
        if isinstance(v, str) and v.strip():
            detail = v
            break
    kind, frag = classify(detail)
    if kind is None:
        emit("server_error", "Claude",
             collapse(detail)[:60] or "model call failed, no error message")
        raise SystemExit(0)
    emit(kind, "Claude", status_of(detail) or frag)
    raise SystemExit(0)

# Neither dialect: raw text — a probe's captured stdout/stderr, an old print-mode
# trace. The LAST matching pattern in the text decides ("ended because" = last);
# when several patterns share a position the earlier (higher-priority) kind wins.
if not raw.strip():
    raise SystemExit(0)
best = None
for kind, pat in PATTERNS:
    for m in pat.finditer(raw):
        if best is None or m.start() >= best[0]:
            best = (m.start(), kind, collapse(m.group(0)))
if best is None:
    raise SystemExit(0)
pos, kind, frag = best
# The status code for the reason comes from the line the last match sits on (the
# code and the words live on the same line; a code elsewhere is another story).
line_start = raw.rfind("\n", 0, pos) + 1
line_of = raw[line_start:pos + 4000].split("\n", 1)[0]
# A billing error may also be wrapped in HTTP 429. Use only the winning line.
if CREDIT_ERROR.search(line_of):
    kind, frag = "no_credit", "out of credits"
emit(kind, "AI provider", status_of(line_of) or frag)
PY
}

# worker_provider_failure <trace_file> — see the header's API block. Wraps the
# python read, keeps the shell contract (rc 0 both ways, one TAB-separated line)
# and scrubs loaded key VALUES out of the reason (WORKER_KEY_NAMES exists only
# after _load_user_keys ran — the guard keeps set -u honest when it has not).
worker_provider_failure() {
  local line kind reason
  [[ -n "${1:-}" ]] || return 0
  line="$(_provider_failure_py "$1")" || line=""
  [[ -n "$line" ]] || return 0
  kind="${line%%$'\t'*}"
  reason="${line#*$'\t'}"
  [[ -n "$kind" && -n "$reason" ]] || return 0
  if [[ -n "${WORKER_KEY_NAMES+x}" ]]; then
    _probe_scrub "$reason"
    reason="$_probe_scrubbed"
  fi
  printf '%s\t%s\n' "$kind" "$reason"
  return 0
}

# The shared FAILED line — the probe's failure wording, tagged per probe:
#   <tag> FAILED (<worker>/<model>): <reason, <=200 chars>
# LIVE-002 item 3: when the captured output (then stderr) classifies as a provider
# end — the SAME worker_provider_failure classifier the wrapper reads — the reason
# gains a leading "[<kind>] " so the wrapper can retry the probe on the same rule
# (the capture files are removed by _probe_cleanup below; the kind must travel ON
# the one line).
# $1 = the tag ("[probe]" / "[probe-tools]"); $2 (optional) = a fixed reason (the
# temp-file failure — no classification then, there is nothing to read). Otherwise
# the reason is built from PROBE_RC, PROBE_REPLY and the last non-empty stderr line
# exactly as BRAIN-003 specified (a 124 from the timeout binary becomes "timed out
# after <secs>s"; empty stderr says so), the key scrub runs BEFORE the truncation
# to 200 chars, and the temp files are removed.
_probe_fail_line() {
  local reason last_err line pf_line pf_kind
  pf_line=""
  if [[ -z "${2:-}" && -n "${PROBE_OUT_FILE:-}" ]]; then
    pf_line="$(worker_provider_failure "$PROBE_OUT_FILE" 2>/dev/null)" || pf_line=""
    if [[ -z "$pf_line" && -n "${PROBE_ERR_FILE:-}" ]]; then
      pf_line="$(worker_provider_failure "$PROBE_ERR_FILE" 2>/dev/null)" || pf_line=""
    fi
  fi
  if [[ -n "${2:-}" ]]; then
    reason="$2"
  elif [[ "${PROBE_RC:-1}" -eq 0 ]]; then
    reason="harness exit code 0 — reply did not contain ok — ${PROBE_REPLY:0:80}"
  else
    reason="harness exit code ${PROBE_RC:-?}"
    if [[ -n "${PROBE_TIMEOUT_BIN:-}" && "${PROBE_RC:-0}" -eq 124 ]]; then
      reason="timed out after ${PROBE_SECS}s"
    fi
    last_err=""
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ -n "$line" ]] && last_err="$line"
    done < "$PROBE_ERR_FILE"
    [[ -n "$last_err" ]] || last_err="no stderr"
    reason="${reason} — ${last_err}"
  fi
  if [[ -n "$pf_line" ]]; then
    pf_kind="${pf_line%%$'\t'*}"
    pf_reason="${pf_line#*$'\t'}"
    # A raw-text capture cannot know the provider — the probe does: the model id's
    # platform prefix names it (zai/… = Z.ai; the claude harness = Claude), so the
    # reason says Z.ai where the classifier had to say "AI provider".
    case "$WORKER_MODEL_ID" in
      zai/*|zai-coding-cn/*) pf_reason="${pf_reason/AI provider/Z.ai}" ;;
      anthropic/*)           pf_reason="${pf_reason/AI provider/Anthropic}" ;;
      openrouter/*)          pf_reason="${pf_reason/AI provider/OpenRouter}" ;;
      openai/*)              pf_reason="${pf_reason/AI provider/OpenAI}" ;;
      claude-*)              pf_reason="${pf_reason/AI provider/Claude}" ;;
    esac
    reason="[${pf_kind}] ${pf_reason} — ${reason}"
  fi
  _probe_scrub "$reason"
  printf '%s FAILED (%s/%s): %s\n' "$1" "${PROBE_WORKER:-?}" "$WORKER_MODEL_ID" "${_probe_scrubbed:0:200}"
  _probe_cleanup
}
# The python half of probe_tools_worker (SYSCHECK-001): reads the probe's stdout
# capture FILE (the argument — a heredoc would replace python's stdin) and prints
# three lines — `names: <space-separated mcp__ tool names, deduped>`, `browser: <n>`
# (mcp__playwright__*) and `database: <m>` (mcp__sqlite__*). Kept at shell top level
# so bash 3.2 never has to parse a heredoc nested inside a command substitution (the
# same rule _keys_env_lines follows).
_probe_tool_lines() {
  python3 - "$1" <<'PY'
import re
import sys

with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
    text = fh.read()
names = []
seen = set()
for tok in re.findall(r"mcp__[A-Za-z0-9_]+", text):
    if tok not in seen:
        seen.add(tok)
        names.append(tok)
print("names: " + " ".join(names))
print("browser: %d" % sum(1 for n in names if n.startswith("mcp__playwright__")))
print("database: %d" % sum(1 for n in names if n.startswith("mcp__sqlite__")))
PY
}

# BRAIN-003: probe_worker — ONE real call that decides whether the chosen
# intelligence answers; the routine runs it before every round (run_scheduled.sh
# STEP 0a, apply_one.sh) so a round never opens LinkedIn for a brain that cannot
# be reached. Arguments are OPTIONAL overrides of the knobs (brief B1):
# [worker] (claude|pi) and/or [model], so one provider can be tested before it is
# saved as the choice; no argument means the saved knobs decide. Same refusals as
# invoke_worker (rc 64, the usual stderr line, nothing launched), then
# _load_user_keys exactly the same way (the user's stored keys ride in the
# environment), then byte-for-byte the argv invoke_worker builds. In a real run
# exactly ONE stdout line:
#   rc 0  "[probe] <worker>/<model> answered: <reply, first 80 chars>" — the
#         harness exited 0 AND the reply contains "ok" (case-insensitive)
#   rc 65 "[probe] FAILED (<worker>/<model>): <reason, <=200 chars>" — the harness
#         exit code (or the timeout) and the last non-empty stderr line; exit 0
#         without "ok" says so and shows the reply
# A probe is never stamped (JOBAPPLY_WORKER/JOBAPPLY_WORKER_MODEL are exported
# only by invoke_worker) and never recorded as a round; every loaded key VALUE is
# scrubbed to <key> before the line is printed; the temp files and the pi agent
# dir are removed on EVERY path. WORKER_LIB_DRY_RUN=1 prints probe-argv: then the
# tokens, rc 0, no call.
probe_worker() {
  local worker="${1:-}" model_override="${2:-}"
  _probe_check_args "$worker" "$model_override" "${3:-}" \
    "worker_lib: usage: worker_lib.sh probe [worker] [model]" || return $?
  if [[ -z "$worker" ]]; then
    worker="$(worker_name)" || return $?
  fi
  PROBE_WORKER="$worker"
  PROBE_ENGINE_CWD=0
  _load_user_keys
  _worker_argv "$worker" "$PROBE_OK_PROMPT" 1 "$model_override" || return $?
  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    _probe_dry_run
    return $?
  fi
  if ! _probe_execute; then
    _probe_fail_line "[probe]" "could not create a temp output file"
    return 65
  fi
  if [[ "$PROBE_RC" -eq 0 ]] && printf '%s' "$PROBE_REPLY" | grep -qi 'ok'; then
    _probe_scrub "$PROBE_REPLY"
    printf '[probe] %s/%s answered: %s\n' "$worker" "$WORKER_MODEL_ID" "${_probe_scrubbed:0:80}"
    _probe_cleanup
    return 0
  fi
  _probe_fail_line "[probe]"
  return 65
}

# SYSCHECK-001: probe_tools_worker — ONE real call that asks the chosen brain to
# NAME the MCP tools it can call, and checks the six names a round depends on
# against the reply (the playwright browser tools and the sqlite database tools).
# TL-013 taught it: a green text probe says nothing about tools. The SAME shared
# machinery as probe_worker — the same overrides, the same key loading, the same
# byte-for-byte invoke_worker argv, the same timeout cap, the same refusals —
# with ONE addition: the claude branch launches from the engine dir
# (PROBE_ENGINE_CWD=1), because claude reads its project MCP config
# (claude_applicator/.mcp.json) from its working directory and that is where the
# rounds run; pi registers the same servers through the guard extension from the
# JOBAPPLY_* environment (absolute paths), so its cwd stays the caller's. In a
# real run exactly ONE stdout line:
#   rc 0  "[probe-tools] <worker>/<model> sees the tools: ok (browser <n>,
#         database <m>)" — all six required names in the reply; n/m are how many
#         playwright/sqlite tools the brain listed in total
#   rc 1  "[probe-tools] FAILED (<worker>/<model>): missing <comma-separated
#         names>" — a reply of NONE or any missing required name (a "NONE" reply
#         lands here with all six missing)
#   rc 65 the probe's FAILED wording ("[probe-tools] FAILED (...): harness exit
#         code N — <last stderr line>" / "timed out after <secs>s") — the harness
#         itself failed, so there is no tool verdict to report
# The caller must export what a round exports: JOBAPPLY_DATA (the sqlite --db-path
# the worker sees) and JOBAPPLY_CDP_PORT; never a stamp (JOBAPPLY_WORKER/
# JOBAPPLY_WORKER_MODEL stay unset), never a key on the line (the same scrub),
# temp files and the pi agent dir removed on EVERY path. WORKER_LIB_DRY_RUN=1
# prints probe-argv: then the tokens, rc 0, no call.
probe_tools_worker() {
  local worker="${1:-}" model_override="${2:-}"
  local tool_info names_line browser_n db_n t missing
  _probe_check_args "$worker" "$model_override" "${3:-}" \
    "worker_lib: usage: worker_lib.sh probe-tools [worker] [model]" || return $?
  if [[ -z "$worker" ]]; then
    worker="$(worker_name)" || return $?
  fi
  PROBE_WORKER="$worker"
  if [[ "$worker" == "claude" ]]; then
    PROBE_ENGINE_CWD=1   # claude reads .mcp.json from its cwd — the engine dir
  else
    PROBE_ENGINE_CWD=0
  fi
  _load_user_keys
  _worker_argv "$worker" "$PROBE_TOOLS_PROMPT" 1 "$model_override" || return $?
  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    _probe_dry_run
    return $?
  fi
  if ! _probe_execute; then
    _probe_fail_line "[probe-tools]" "could not create a temp output file"
    return 65
  fi
  if [[ "$PROBE_RC" -ne 0 ]]; then
    _probe_fail_line "[probe-tools]"
    return 65
  fi
  tool_info="$(_probe_tool_lines "$PROBE_OUT_FILE")" || {
    _probe_fail_line "[probe-tools]" "could not parse the reply"
    return 65
  }
  names_line="$(printf '%s\n' "$tool_info" | sed -n 's/^names: //p')"
  browser_n="$(printf '%s\n' "$tool_info" | sed -n 's/^browser: //p')"
  db_n="$(printf '%s\n' "$tool_info" | sed -n 's/^database: //p')"
  missing=""
  for t in $PROBE_TOOLS_REQUIRED; do
    case " $names_line " in
      *" $t "*) : ;;
      *) missing="${missing:+$missing, }$t" ;;
    esac
  done
  if [[ -z "$missing" ]]; then
    printf '[probe-tools] %s/%s sees the tools: ok (browser %s, database %s)\n' \
      "$worker" "$WORKER_MODEL_ID" "${browser_n:-0}" "${db_n:-0}"
    _probe_cleanup
    return 0
  fi
  _probe_scrub "missing $missing"
  printf '[probe-tools] FAILED (%s/%s): %s\n' "$worker" "$WORKER_MODEL_ID" "$_probe_scrubbed"
  _probe_cleanup
  return 1
}

# ------------------------------------------------------------------------------
# ONEAI-001 (2026-12-10): text_worker — ONE tool-less text call with the SAVED brain,
# the writer's model call (WRITER-001 b). See the header's API block for the contract.
#
# The argv builder, kept separate from _worker_argv ON PURPOSE: a text call shares the
# knobs, the key loading, the refusals and the scrub with the probes, but its argv is a
# DIFFERENT rail — no tools, no MCP, no guard extension, no builtin:mcp, no --skill,
# no --mode (default text), no --approve (nothing project-local is discovered at all).
# Globals it sets: TEXT_ARGV (the argv), TEXT_AGENT_DIR (pi only: the fresh sandbox dir
# the CALLER removes), WORKER_MODEL_ID (the resolved model, for the identity line).
# rc=64 with the usual stderr line when pi has no WORKER_MODEL (checked BEFORE the
# mktemp, like _worker_argv). bash 3.2: the array travels as a global.
_text_worker_argv() {
  local worker="$1" model_override="${2:-}" model pi_bin
  TEXT_ARGV=()
  TEXT_AGENT_DIR=""
  WORKER_MODEL_ID=""
  case "$worker" in
    claude)
      # The knob IS honored on this branch, default claude-haiku-5-5 — the same
      # resolution a round's claude branch uses; an explicit `text claude <model>`
      # override wins (the probes' rule).
      if [[ -n "$model_override" ]]; then
        model="$model_override"
      else
        model="$(worker_model claude-haiku-5-5)"
      fi
      WORKER_MODEL_ID="$model"
      # Prompt on STDIN (the caller redirects), reply as ONE json envelope on stdout;
      # --tools "" = no tools; a fresh temp cwd (set by text_worker) keeps claude from
      # discovering any project .mcp.json/CLAUDE.md.
      TEXT_ARGV=("${WORKER_CLAUDE_BIN:-$HOME/.local/bin/claude}" -p
            --model "$model"
            --output-format json
            --tools "")
      ;;
    pi)
      # No default model: the model that ran must be recorded (the probes' rule).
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
      # An empty pi of its own (PI_CODING_AGENT_DIR = a fresh temp dir, removed by the
      # caller on every path), EVERYTHING discovery-shaped switched off, no session.
      # -p reads the prompt from piped stdin (pi prepends piped stdin to the first
      # prompt) — a ~40 KB writer prompt never rides the command line. Credentials
      # ride in the environment (ZAI_API_KEY, ANTHROPIC_API_KEY, OPENROUTER_API_KEY,
      # …), loaded by _load_user_keys before this build. ONEAI-001 (2026-12-10):
      # --mode json — the stdout is pi's JSON event stream, so the token usage
      # (every assistant message_end's message.usage, the same read app/lib/usage.py
      # makes) can be recorded; the reply is the LAST assistant message_end's text
      # (_pi_text_reply, with a plain-text fallback for non-JSON stdout).
      TEXT_AGENT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/jobapply-pi.XXXXXX")"
      export PI_CODING_AGENT_DIR="$TEXT_AGENT_DIR"
      worker_pi_catalog "$TEXT_AGENT_DIR"
      TEXT_ARGV=("$pi_bin" -p
            --model "$model"
            --no-session
            --no-tools
            --no-mcp
            -ne -ns -np -nc --no-themes
            --mode json)
      ;;
  esac
  return 0
}

# Remove every temp file/dir one text_worker call made — on EVERY path.
_text_cleanup() {
  [[ -n "${TEXT_PROMPT_FILE:-}" ]] && rm -f "$TEXT_PROMPT_FILE"
  [[ -n "${TEXT_OUT_FILE:-}" ]] && rm -f "$TEXT_OUT_FILE"
  [[ -n "${TEXT_ERR_FILE:-}" ]] && rm -f "$TEXT_ERR_FILE"
  [[ -n "${TEXT_WORKDIR:-}" ]] && rm -rf "$TEXT_WORKDIR"
  [[ -n "${TEXT_AGENT_DIR:-}" ]] && rm -rf "$TEXT_AGENT_DIR"
  return 0
}

# The ONE failure line, STDERR only: "[text] FAILED (<worker>/<model>): <reason>" —
# the key scrub runs BEFORE the truncation to 200 chars (the probes' rule), and the
# temp files/dirs are removed. stdout stays empty on every failure, so a caller that
# captures stdout never sees anything but a reply.
_text_fail_line() {
  _probe_scrub "$2"
  printf '[text] FAILED (%s/%s): %s\n' "$1" "${WORKER_MODEL_ID:-?}" "${_probe_scrubbed:0:200}" >&2
  _text_cleanup
}

# The claude branch's reply extraction: reads the ONE --output-format json envelope
# FILE (the argument) and prints the envelope's .result text. rc 0 = the text; any
# other rc = unusable, with the reason on the python side's stderr — which the caller
# captures (2>&1 into the same variable) so the failure line can scrub it. Kept at
# shell top level like _keys_env_lines: bash 3.2 mis-parses a heredoc nested inside a
# command substitution.
# Provider refusals pass through (2026-12-11, symmetric with _pi_text_reply): an
# is_error envelope that CARRIES the provider's words (in its result / error /
# errorMessage field — billing and rate-limit text lands there) says
# `claude is_error (<subtype>): <those words>` (newlines collapsed) instead of the
# bare subtype, so friendly.py can map 402/429/insufficient/quota/billing. The
# caller's _text_fail_line scrubs and caps the line as ever; an is_error envelope
# with no provider text keeps the old wording.
_claude_text_reply() {
  python3 - "$1" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
        envelope = json.load(fh)
except Exception as exc:
    sys.stderr.write("envelope not valid JSON: %s" % exc)
    raise SystemExit(2)
if envelope.get("is_error"):
    detail = ""
    for field in ("result", "error", "errorMessage"):
        value = envelope.get(field)
        if isinstance(value, str) and value.strip():
            detail = " ".join(value.split())
            break
    if detail:
        sys.stderr.write("claude is_error (%s): %s" % (envelope.get("subtype") or "error", detail))
    else:
        sys.stderr.write("model call reported is_error: %s" % envelope.get("subtype"))
    raise SystemExit(3)
text = envelope.get("result")
if not isinstance(text, str) or not text.strip():
    sys.stderr.write("envelope has no usable .result text")
    raise SystemExit(4)
sys.stdout.write(text)
PY
}

# ONEAI-001 (2026-12-10, usage split): the pi branch's reply extraction — reads the
# captured stdout FILE (the argument): pi --mode json writes one JSON event per line,
# and the reply is the LAST assistant message_end's text (text blocks joined with a
# space — the same read obs_common/trace_result.py makes for a round's summary). A
# stdout that carries no pi JSON event at all (a fake/odd harness, plain text) falls
# back to the RAW file content — the pre-2026-12-10 behavior — so a harness that
# never speaks the event stream still answers. rc 0 = the text; otherwise the reason
# lands on stderr for the caller's failure line (same contract as _claude_text_reply).
# Provider refusals pass through (2026-12-11): the LAST assistant message_end's
# `stopReason`/`errorMessage` — the fields obs_common.py reads for a round — decide:
#   error|aborted -> rc 5, stderr `pi <stopReason>: <errorMessage>` (newlines
#     collapsed, an empty message says "no message") — EVEN when the message also
#     carried text, a partial answer must never read as success;
#   length -> rc 5, stderr `pi length: the answer was cut off before the end
#     (output limit)` — cut-off text must never read as a complete answer.
# The caller's _text_fail_line scrubs the key values out and caps at 200 chars, so
# the provider's words reach the app's FAILED reason (friendly.py maps 402/429/
# insufficient/quota/billing/credit/balance). A retried call (pi auto_retry) ends
# with its own message_end, whose stopReason is the last one — a retry that
# succeeds still reads as success.
_pi_text_reply() {
  python3 - "$1" <<'PY'
import json
import sys

reply = ""
saw_pi = False
stop = ""
err_msg = ""
try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
except OSError as exc:
    sys.stderr.write("could not read the harness output: %s" % exc)
    raise SystemExit(2)
for line in raw.splitlines():
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        ev = json.loads(line)
    except ValueError:
        continue
    if not isinstance(ev, dict):
        continue
    if ev.get("type") == "session":
        saw_pi = True
        continue
    if ev.get("type") != "message_end":
        continue
    msg = ev.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        continue
    saw_pi = True
    stop = str(msg.get("stopReason") or "")
    err_msg = str(msg.get("errorMessage") or "")
    content = msg.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            (b.get("text") or "") for b in content
            if isinstance(b, dict) and b.get("type") == "text")
    else:
        text = ""
    if text.strip():
        reply = text
if saw_pi:
    if stop in ("error", "aborted"):
        sys.stderr.write("pi %s: %s" % (stop, " ".join(err_msg.split()) or "no message"))
        raise SystemExit(5)
    if stop == "length":
        sys.stderr.write("pi length: the answer was cut off before the end (output limit)")
        raise SystemExit(5)
    if not reply.strip():
        sys.stderr.write("pi event stream carried no assistant text")
        raise SystemExit(4)
    sys.stdout.write(reply)
    raise SystemExit(0)
sys.stdout.write(raw)   # not a pi event stream: the raw stdout IS the reply
PY
}

# ONEAI-001 (2026-12-10, usage split): the token usage of one text call, read the
# same way app/lib/usage.py reads traces. Both helpers take the captured stdout FILE
# and print ONE line of space-separated key=value pairs — input, output, cache_read,
# cache_create, cost_usd, model (the model id the HARNESS reported; empty when it
# said none) — summed over every assistant turn for pi. rc 1 with no output when no
# usable usage shape was found (a fake harness, a killed run): the caller records
# nothing then, and the call itself still succeeds.
_claude_text_usage() {
  python3 - "$1" <<'PY'
import json
import sys


def num(raw, *names):
    for n in names:
        v = raw.get(n)
        if isinstance(v, (int, float)):
            return int(v)
    return 0


try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
        envelope = json.load(fh)
except Exception:
    raise SystemExit(1)
raw = envelope.get("usage")
if not isinstance(raw, dict):
    raise SystemExit(1)
cost = envelope.get("total_cost_usd")
print("input=%d output=%d cache_read=%d cache_create=%d cost_usd=%s model=%s" % (
    num(raw, "input_tokens", "inputTokens"),
    num(raw, "output_tokens", "outputTokens"),
    num(raw, "cache_read_input_tokens", "cacheReadInputTokens"),
    num(raw, "cache_creation_input_tokens", "cacheCreationInputTokens"),
    float(cost) if isinstance(cost, (int, float)) else 0,
    str(envelope.get("model") or "")))
PY
}

_pi_text_usage() {
  python3 - "$1" <<'PY'
import json
import sys


def num(raw, *names):
    for n in names:
        v = raw.get(n)
        if isinstance(v, (int, float)):
            return int(v)
    return 0


found = False
model = ""
total_in = total_out = total_cr = total_cc = 0
cost = 0.0
try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict) or ev.get("type") != "message_end":
                continue
            msg = ev.get("message")
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            raw = msg.get("usage")
            if isinstance(raw, dict):
                found = True
                total_in += num(raw, "input")
                total_out += num(raw, "output")
                total_cr += num(raw, "cacheRead")
                total_cc += num(raw, "cacheWrite")
                c = raw.get("cost")
                if isinstance(c, dict) and isinstance(c.get("total"), (int, float)):
                    cost += float(c["total"])
            if not model and isinstance(msg.get("model"), str):
                model = msg["model"]
except OSError:
    raise SystemExit(1)
if not found:
    raise SystemExit(1)
print("input=%d output=%d cache_read=%d cache_create=%d cost_usd=%s model=%s" % (
    total_in, total_out, total_cr, total_cc, round(cost, 6), model))
PY
}

# ONEAI-001 (2026-12-10, usage split): append ONE line per successful call to the
# TEXT USAGE FILE — {"at": local ISO, "part": WORKER_LIB_TEXT_PART (default
# "text"), "worker", "model", "input", "output", "cache_read", "cache_create",
# "cost_usd"} — a JSON object written by python (never hand-rolled, never any
# prompt or reply text). $1 = the usage line from _claude_text_usage/_pi_text_usage
# (EMPTY = no parseable usage: nothing recorded, never an error), $2 = the worker,
# $3 = the launched model id (used when the harness named none), $4 = the file.
# THIS NEVER FAILS THE CALL: every failure is at most one stderr note, rc always 0.
_record_text_usage() {
  local usage_line="$1" worker="$2" launched_model="$3"
  local usage_file="${WORKER_LIB_TEXT_USAGE_FILE:-}"
  if [[ -z "$usage_file" ]]; then
    if [[ -n "${JOBAPPLY_DATA:-}" ]]; then
      usage_file="$JOBAPPLY_DATA/output/text_usage.ndjson"
    else
      usage_file="$WORKER_LIB_DIR/../output/text_usage.ndjson"
    fi
  fi
  [[ -n "$usage_line" ]] || return 0
  local input=0 output=0 cache_read=0 cache_create=0 cost_usd=0 model="$launched_model"
  local kv k v
  for kv in $usage_line; do
    k="${kv%%=*}"
    v="${kv#*=}"
    case "$k" in
      input) input="$v" ;;
      output) output="$v" ;;
      cache_read) cache_read="$v" ;;
      cache_create) cache_create="$v" ;;
      cost_usd) cost_usd="$v" ;;
      model) [[ -n "$v" ]] && model="$v" ;;
    esac
  done
  local part="${WORKER_LIB_TEXT_PART:-text}"
  mkdir -p "$(dirname "$usage_file")" 2>/dev/null || {
    printf '[text] usage not recorded: cannot create %s\n' "$(dirname "$usage_file")" >&2
    return 0
  }
  python3 - "$usage_file" "$part" "$worker" "$model" \
    "$input" "$output" "$cache_read" "$cache_create" "$cost_usd" <<'PY'
import datetime
import json
import sys

path, part, worker, model = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
record = {
    "at": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    "part": part,
    "worker": worker,
    "model": model,
    "input": int(sys.argv[5]),
    "output": int(sys.argv[6]),
    "cache_read": int(sys.argv[7]),
    "cache_create": int(sys.argv[8]),
    "cost_usd": float(sys.argv[9]),
}
try:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
except OSError as exc:
    sys.stderr.write("[text] usage not recorded: %s\n" % exc)
PY
  return 0
}

# text_worker — see the header's API block for the full contract. In a real run ALL of
# stdout is the reply text (rc 0) or stdout is empty with ONE scrubbed [text] FAILED
# line on stderr (rc 65) or the usual refusal (rc 64). WORKER_LIB_DRY_RUN=1 prints
# "text-argv:" then the tokens, rc 0, nothing launched. Sets TEXT_IDENTITY once the
# argv is built (survives for an in-process caller; a subshell caller cannot see it).
text_worker() {
  local worker="${1:-}" model_override="${2:-}"
  local reply="" parse_rc=0 rc=0 last_err="" line="" usage_line=""
  TEXT_IDENTITY=""
  TEXT_PROMPT_FILE="" TEXT_OUT_FILE="" TEXT_ERR_FILE="" TEXT_WORKDIR="" TEXT_AGENT_DIR=""
  _probe_check_args "$worker" "$model_override" "${3:-}" \
    "worker_lib: usage: worker_lib.sh text [worker] [model]" || return $?
  if [[ -z "$worker" ]]; then
    worker="$(worker_name)" || return $?
  fi
  _load_user_keys
  _text_worker_argv "$worker" "$model_override" || return $?
  TEXT_IDENTITY="$worker/$WORKER_MODEL_ID"
  # The cap: default 180 s, overridable; a garbage value falls back to the default.
  TEXT_TIMEOUT_SECS="${WORKER_LIB_TEXT_TIMEOUT:-180}"
  [[ "$TEXT_TIMEOUT_SECS" =~ ^[0-9]+$ ]] || TEXT_TIMEOUT_SECS=180
  if [[ "${WORKER_LIB_DRY_RUN:-0}" == "1" ]]; then
    printf 'text-argv:\n'
    printf '%s\n' "${TEXT_ARGV[@]}"
    [[ -n "$TEXT_AGENT_DIR" ]] && rm -rf "$TEXT_AGENT_DIR"
    return 0
  fi
  # The prompt arrives on STDIN — capture it once; both branches read it from this
  # file, so no prompt text ever rides the command line (a writer prompt runs to
  # ~40 KB: the QA bank plus the job description). The caller MUST pipe the prompt in.
  TEXT_PROMPT_FILE="$(mktemp "${TMPDIR:-/tmp}/jobapply-text.XXXXXX")" || {
    _text_fail_line "$worker" "could not create a temp prompt file"
    return 65
  }
  cat > "$TEXT_PROMPT_FILE"
  TEXT_OUT_FILE="$(mktemp "${TMPDIR:-/tmp}/jobapply-text.XXXXXX")" || {
    _text_fail_line "$worker" "could not create a temp output file"
    return 65
  }
  TEXT_ERR_FILE="$(mktemp "${TMPDIR:-/tmp}/jobapply-text.XXXXXX")" || {
    _text_fail_line "$worker" "could not create a temp stderr file"
    return 65
  }
  TEXT_WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/jobapply-text-cwd.XXXXXX")" || {
    _text_fail_line "$worker" "could not create a temp working dir"
    return 65
  }
  TEXT_MARK="$TEXT_WORKDIR/.timed_out"
  # Launch from a fresh temp cwd OUTSIDE the repo (claude would otherwise discover the
  # engine dir's .mcp.json/CLAUDE.md from its working directory), bounded by the
  # poll-then-kill watcher write.sh proved (its lesson travels with it): the harness's
  # stdout/stderr go to temp FILES, the watcher's WHOLE job is redirected to /dev/null
  # (a watcher whose own descendants hold the command-substitution pipe makes every
  # call appear to hang), it polls kill -0 in 1 s steps and — only when the cap has
  # passed — marks the timeout and kills the process and its direct children. The
  # marker is read AFTER the watcher is reaped, so it is stable.
  (
    cd "$TEXT_WORKDIR" || exit 1
    "${TEXT_ARGV[@]}" < "$TEXT_PROMPT_FILE" > "$TEXT_OUT_FILE" 2> "$TEXT_ERR_FILE"
  ) &
  local cmd_pid=$!
  (
    waited=0
    while kill -0 "$cmd_pid" 2>/dev/null && [[ $waited -lt $TEXT_TIMEOUT_SECS ]]; do
      sleep 1
      waited=$((waited + 1))
    done
    if kill -0 "$cmd_pid" 2>/dev/null; then
      printf '1' > "$TEXT_MARK"
      kill -9 "$cmd_pid" 2>/dev/null
      pkill -9 -P "$cmd_pid" 2>/dev/null
    fi
  ) >/dev/null 2>&1 &
  local watcher_pid=$!
  wait "$cmd_pid" 2>/dev/null
  rc=$?
  kill "$watcher_pid" 2>/dev/null
  wait "$watcher_pid" 2>/dev/null

  if [[ -s "$TEXT_MARK" ]]; then
    _text_fail_line "$worker" "timed out after ${TEXT_TIMEOUT_SECS}s"
    return 65
  fi
  if [[ "$rc" -ne 0 ]]; then
    last_err=""
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ -n "$line" ]] && last_err="$line"
    done < "$TEXT_ERR_FILE"
    [[ -n "$last_err" ]] || last_err="no stderr"
    _text_fail_line "$worker" "harness exit code $rc — $last_err"
    return 65
  fi
  if [[ "$worker" == "claude" ]]; then
    reply="$(_claude_text_reply "$TEXT_OUT_FILE" 2>&1)"
    parse_rc=$?
    if [[ "$parse_rc" -ne 0 ]]; then
      _text_fail_line "$worker" "${reply:-claude envelope unreadable}"
      return 65
    fi
  else
    # ONEAI-001 (usage split): pi runs --mode json, so the reply is read out of the
    # event stream (_pi_text_reply — a plain-text stdout still reads as the reply).
    reply="$(_pi_text_reply "$TEXT_OUT_FILE" 2>&1)"
    parse_rc=$?
    if [[ "$parse_rc" -ne 0 ]]; then
      _text_fail_line "$worker" "${reply:-pi output unreadable}"
      return 65
    fi
  fi
  if [[ -z "${reply// /}" ]]; then
    _text_fail_line "$worker" "empty reply"
    return 65
  fi
  # ONEAI-001 (usage split): ONE usage line per successful call, read from the same
  # captured output BEFORE the temp files are removed; a failure to record never
  # fails the call (_record_text_usage returns 0 on every path).
  if [[ "$worker" == "claude" ]]; then
    usage_line="$(_claude_text_usage "$TEXT_OUT_FILE" 2>/dev/null)" || usage_line=""
  else
    usage_line="$(_pi_text_usage "$TEXT_OUT_FILE" 2>/dev/null)" || usage_line=""
  fi
  _record_text_usage "$usage_line" "$worker" "$WORKER_MODEL_ID"
  _text_cleanup
  printf '%s' "$reply"
  return 0
}

# ------------------------------------------------------------------------------
# CAP-001 (b) — the time limit of a round (and of a single-URL apply).
#
# Nothing else limits the wall-clock time of a round: a stuck AI, a hung probe or a stuck
# mail agent ran until somebody killed it, kept the lock and never wrote the final health
# line. The wrappers (run_scheduled.sh, apply_one.sh) call tl_init once, then start every
# step that can hang through `tl_run <command…>` and check `tl_reached` / `tl_gate`
# between launches. API (globals are plain shell variables, bash 3.2, no arrays):
#   tl_init <config key> <default minutes> <env seconds> <round|apply>
#                       the limit: <env seconds> (a positive whole number, the test
#                       knob) wins; else `<config key>: N` in the user's run_config.txt
#                       (data root, else this folder) when N is a positive whole number;
#                       else <default minutes>. 0, empty or a non-number NEVER means "no
#                       limit" — it falls back to the default, with one plain line for a
#                       bad config value. Prints `[0] time limit for this <round|apply>: N min`.
#   tl_reached          rc 0 when the limit is reached (or a step was already stopped by it)
#   tl_gate             rc 0 + the stop line when the limit is reached — "launch nothing more"
#   tl_run <cmd…>       run a command or shell function in the background under the limit,
#                       with the caller's redirections; rc = the command's own rc. At the
#                       limit: the stop line, then the command and EVERYTHING it started
#                       (pi/claude, the MCP servers started through npx/uvx, their
#                       children) get a polite TERM, a short wait
#                       (JOBAPPLY_KILL_GRACE_SECONDS, default 5), then KILL; rc 71 and
#                       TL_STOPPED=1. The pids come from the round's own process tree
#                       (the pid of the background command and its descendants) — never a
#                       process name, never a port, never a process group: Chrome (started
#                       with `open`) is not in that tree and is never signalled.
#   tl_text / tl_words  "180 min" (or "3 s" for a test limit) / "3 hours"
# Globals the wrapper reads: TL_HIT (the limit stopped or refused something, sticky),
# TL_STOPPED (this tl_run was stopped or refused), TL_STEP_LABEL (the [label] of the stop line).
#
# STOP-001 (HANDOFF-001 R4) — "Stop this run". The user's request uses the same machinery:
#   tl_stop_init <lock dir> <run id>   writes <lock dir>/run; from then on a file
#                       <lock dir>/stop holding exactly this run id stops the run. Both live
#                       in the lock, so a request can never reach a later run.
#   tl_rc               the stop code: 74 = stopped by the user, 71 = the time limit
#   tl_sleep <seconds>  a wait the user's stop (or the limit) ends early
# record.py refuses a new `pending` row once a stop is asked for, so no further Submit
# starts. An application whose pending row is already written may finish its confirmation
# (at most JOBAPPLY_STOP_GRACE_SECONDS, default 120) before the AI is stopped.
# ------------------------------------------------------------------------------
TL_STOP_FILE=""
TL_RUN_ID=""
TL_USER_STOP=0
TL_STOP_SEEN=""
TL_HIT=0
TL_STOPPED=0
TL_STEP_LABEL="?"
TL_END_WORD="round"
TL_LIMIT_SECS=0
TL_DEADLINE=""
TL_SLEEP=/bin/sleep
[[ -x "$TL_SLEEP" ]] || TL_SLEEP="$(command -v sleep 2>/dev/null || echo sleep)"

_tl_is_count() {   # a positive whole number of at most 7 digits (no octal surprises)
  case "$1" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [[ "${#1}" -le 7 ]] || return 1
  (( 10#$1 > 0 ))
}

tl_init() {
  local key="$1" defmin="$2" envsecs="${3:-}" word="${4:-round}" cfg raw secs=""
  TL_END_WORD="$word"
  TL_HIT=0
  TL_STOPPED=0
  if _tl_is_count "$envsecs"; then
    secs=$(( 10#$envsecs ))
  else
    cfg="${JOBAPPLY_DATA:-$WORKER_LIB_DIR}/run_config.txt"
    raw="$(sed -n "s/^$key:[[:space:]]*\([^#]*\).*/\1/p" "$cfg" 2>/dev/null | head -1)" || raw=""
    raw="${raw%"${raw##*[![:space:]]}"}"
    raw="${raw#"${raw%%[![:space:]]*}"}"
    if _tl_is_count "$raw"; then
      secs=$(( 10#$raw * 60 ))
    else
      [[ -n "$raw" ]] && printf "[0] %s '%s' is not a usable number — using %s min\n" "$key" "$raw" "$defmin"
      secs=$(( defmin * 60 ))
    fi
  fi
  TL_LIMIT_SECS=$secs
  TL_DEADLINE=$(( SECONDS + secs ))
  printf '[0] time limit for this %s: %s\n' "$word" "$(tl_text)"
  return 0
}

tl_text() {
  if (( TL_LIMIT_SECS % 60 == 0 )); then printf '%s min' $(( TL_LIMIT_SECS / 60 )); else printf '%s s' "$TL_LIMIT_SECS"; fi
}

tl_words() {
  local h
  if (( TL_LIMIT_SECS % 3600 == 0 )); then
    h=$(( TL_LIMIT_SECS / 3600 ))
    if (( h == 1 )); then printf '1 hour'; else printf '%s hours' "$h"; fi
  else
    tl_text
  fi
}

tl_stop_init() {
  TL_RUN_ID="$2"
  TL_STOP_FILE="$1/stop"
  printf '%s\n' "$2" > "$1/run"
}

_tl_user_stop() {   # rc 0 = the user asked to stop THIS run (sticky)
  (( TL_USER_STOP == 1 )) && return 0
  [[ -n "$TL_STOP_FILE" && -f "$TL_STOP_FILE" ]] || return 1
  local asked=""
  read -r asked 2>/dev/null < "$TL_STOP_FILE" || true
  [[ -n "$asked" && "$asked" == "$TL_RUN_ID" ]] || return 1
  TL_USER_STOP=1
  TL_STOP_SEEN=$SECONDS
  return 0
}

tl_rc() { if (( TL_USER_STOP == 1 )); then printf 74; else printf 71; fi; }

tl_sleep() {
  local left="$1"
  while (( left > 0 )); do
    tl_reached && return 0
    sleep 1
    left=$(( left - 1 ))
  done
}

# rc 0 = keep the AI running a little longer: the stop is brand new (a record.py call that
# passed its own check may still be writing), or a Submit is waiting for its confirmation.
# A database that cannot be read counts as "a Submit may be open".
_tl_submit_open() {
  (( TL_USER_STOP == 1 )) || return 1
  local waited=$(( SECONDS - TL_STOP_SEEN )) grace="${JOBAPPLY_STOP_GRACE_SECONDS:-120}" n
  _tl_is_count "$grace" || grace=120
  (( waited < grace && SECONDS < TL_DEADLINE )) || return 1
  (( waited < 2 )) && return 0
  [[ -n "${JOBAPPLY_ROUND_START:-}" ]] || return 1   # no application work yet
  n="$(sqlite3 -readonly "${JOBAPPLY_DATA:-$WORKER_LIB_DIR}/applications.db" \
       "SELECT COUNT(*) FROM applications WHERE status='pending' AND status_updated_at >= '$JOBAPPLY_ROUND_START';" 2>/dev/null)" || return 0
  [[ "$n" != "0" ]]
}

tl_reached() {
  [[ -n "$TL_DEADLINE" ]] || return 1
  _tl_user_stop && return 0
  (( TL_HIT == 1 )) && return 0
  (( SECONDS >= TL_DEADLINE ))
}

_tl_announce() {
  if (( TL_USER_STOP == 1 )); then
    printf '[%s] stopped by the user — stopping the AI and ending the %s\n' "$TL_STEP_LABEL" "$TL_END_WORD"
    return 0
  fi
  printf '[%s] time limit reached (%s) — stopping the AI and ending the %s\n' "$TL_STEP_LABEL" "$(tl_text)" "$TL_END_WORD"
}

tl_gate() {
  tl_reached || return 1
  if (( TL_HIT == 0 )); then _tl_announce; fi
  TL_HIT=1
  return 0
}

# The pid and every descendant of it, one per line, from the process table. A Chrome
# started with a DevTools port is never listed (it is not ours; belt and braces — the
# user's Chrome is started with `open` and is not a child of the round anyway). When ps
# fails only the root itself is printed.
_tl_tree() {
  /bin/ps -axww -o pid=,ppid=,command= 2>/dev/null | awk -v root="$1" '
    { pid=$1; par=$2; kids[par]=kids[par] " " pid
      c=$0; sub(/^[ \t]*[0-9]+[ \t]+[0-9]+[ \t]*/, "", c); cmd[pid]=c }
    END {
      n=1; q[1]=root; seen[root]=1
      for (i=1; i<=n; i++) {
        p=q[i]
        if (p != root && cmd[p] ~ /remote-debugging-port/) continue
        print p
        m=split(kids[p], a, " ")
        for (j=1; j<=m; j++) if (!(a[j] in seen)) { seen[a[j]]=1; q[++n]=a[j] }
      }
    }'
}

_tl_any_alive() {   # rc 0 when any pid given is still running
  local p
  for p in "$@"; do
    kill -0 "$p" 2>/dev/null && return 0
  done
  return 1
}

# Stop <root pid> and everything it started: TERM, a short wait, KILL. Never signals this
# shell, its parent or pid 1. rc 0 = all gone, 1 = something would not die (a plain line says so).
tl_kill_tree() {
  local root="$1" pids p all grace ticks i seen
  _tl_is_count "$root" || return 1
  (( 10#$root > 1 )) || return 1
  # Freeze first, list again until nothing new appears, then end it: a child started between
  # one listing and the signal would lose its parent and go on working unseen (STOP-001).
  pids=" "
  for (( i = 0; i < 10; i++ )); do
    seen="$pids"
    for p in $(_tl_tree "$root"); do
      case "$p" in ''|*[!0-9]*) continue ;; esac
      [[ "$p" == "$$" || "$p" == "$PPID" || "$p" == "1" || "$p" == "0" ]] && continue
      [[ "$pids" == *" $p "* ]] && continue
      kill -STOP "$p" 2>/dev/null
      pids="$pids$p "
    done
    [[ "$pids" == "$seen" ]] && break
  done
  for p in $pids; do kill -TERM "$p" 2>/dev/null; done
  for p in $pids; do kill -CONT "$p" 2>/dev/null; done
  grace="${JOBAPPLY_KILL_GRACE_SECONDS:-5}"
  _tl_is_count "$grace" || grace=5
  ticks=$(( grace * 4 ))
  for (( i = 0; i < ticks; i++ )); do
    _tl_any_alive $pids || return 0
    "$TL_SLEEP" 0.25
  done
  # Still alive after the polite wait: hard stop. Processes the survivors started in the
  # meantime are in the fresh snapshot; the first list stays in (they may have been
  # re-parented by now).
  all="$pids"
  for p in $(_tl_tree "$root"); do
    case "$p" in ''|*[!0-9]*) continue ;; esac
    [[ "$p" == "$$" || "$p" == "$PPID" || "$p" == "1" || "$p" == "0" ]] && continue
    all="$all $p"
  done
  for p in $all; do kill -KILL "$p" 2>/dev/null; done
  for (( i = 0; i < 8; i++ )); do
    _tl_any_alive $all || return 0
    "$TL_SLEEP" 0.25
  done
  printf '[%s] WARNING: some processes of the stopped AI did not end — check Activity Monitor (started from pid %s)\n' "$TL_STEP_LABEL" "$root"
  return 1
}

# A background step ignores Ctrl-C (bash starts async commands with SIGINT ignored), so when the
# wrapper itself is interrupted (Ctrl-C, a TERM from launchd, a closed terminal) the step and
# its tree are stopped here instead of being left running with nobody waiting for them.
TL_STEP_PID=""
_tl_abort() {   # $1 = the exit code
  trap - INT TERM HUP
  if [[ -n "$TL_STEP_PID" ]]; then
    printf '[%s] interrupted — stopping the AI and everything it started\n' "$TL_STEP_LABEL"
    tl_kill_tree "$TL_STEP_PID" >/dev/null 2>&1 || true
  fi
  exit "$1"
}

tl_run() {
  local pid rc
  TL_STOPPED=0
  if tl_reached; then
    if (( TL_HIT == 0 )); then _tl_announce; fi
    TL_HIT=1
    TL_STOPPED=1
    return "$(tl_rc)"
  fi
  "$@" &
  pid=$!
  TL_STEP_PID=$pid
  trap '_tl_abort 130' INT
  trap '_tl_abort 143' TERM
  trap '_tl_abort 129' HUP
  # The braces keep bash's own "Terminated: 15" notice for a stopped step out of the log.
  {
    while kill -0 "$pid" 2>/dev/null; do
      if tl_reached && ! _tl_submit_open; then
        _tl_announce
        TL_HIT=1
        TL_STOPPED=1
        tl_kill_tree "$pid" || true
        break
      fi
      "$TL_SLEEP" 0.25
    done
    if kill -0 "$pid" 2>/dev/null; then
      rc=71   # would not die even after KILL — never wait on it (the warning is printed)
    else
      wait "$pid"
      rc=$?
    fi
  } 2>/dev/null
  TL_STEP_PID=""
  trap - INT TERM HUP
  if (( TL_STOPPED == 1 )); then return "$(tl_rc)"; fi
  return $rc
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
    probe-tools)
      probe_tools_worker "${@:2}"
      exit $?
      ;;
    text)
      text_worker "${@:2}"
      exit $?
      ;;
    "")
      exit 0   # executed with no argument: nothing to do
      ;;
    *)
      printf 'usage: worker_lib.sh probe [worker] [model] — one real call that decides whether the chosen intelligence answers (rc 0 answered, 65 failed, 64 refused)\n' >&2
      printf '       worker_lib.sh probe-tools [worker] [model] — one real call that checks the brain SEES the MCP tools a round needs (rc 0 sees, 1 missing, 65 failed, 64 refused)\n' >&2
      printf '       worker_lib.sh text [worker] [model] — ONE tool-less text call with the saved brain; the prompt rides on STDIN, the plain reply is ALL of stdout (rc 0 answered, 65 failed, 64 refused)\n' >&2
      exit 64
      ;;
  esac
fi
