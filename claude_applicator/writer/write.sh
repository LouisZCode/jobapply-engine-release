#!/usr/bin/env bash
# writer/write.sh — ghostwrites job-application screener answers and cover letters,
# AS the configured user identity (user.env USER_FULL_NAME / USER_FIRST_NAME, generated
# by setup/render_templates.py from profile.yaml), grounded strictly in the QA bank +
# the job description.
#
# Standalone "phone a tool" CLI, same contract shape as inbox_reader/find_verification.py:
# the apply agent (the round's saved AI driving a browser) shells out to this
# script the moment a form demands custom free text, reads exactly ONE JSON object back
# off stdout, and acts on `status` alone. This script never touches the browser, never
# touches applications.db, never prompts a human — it is a pure text generator with a
# hard grounding contract enforced by WRITER.md (the ghostwriter's system prompt).
#
# ONEAI-001 / WRITER-001 (2026-12-10): ONE AI per user for every part. Every model call
# here — the answer call, the em-dash rewrite, the polish pass — goes through
# worker_lib.sh's text_worker (sourced below, called in-process), i.e. the SAME saved
# worker + model the application round runs (WORKER / WORKER_MODEL in run_config.txt
# under the data root, resolved fresh per call). There is no hard-coded CLI and no
# hard-coded model anywhere in this file. The timeout cap, the fresh temp cwd, the
# pi sandbox and the key scrub are owned by text_worker.
#
# Usage:
#   ./write.sh --type question --question "TEXT" --jd-file PATH --company "NAME" \
#       --title "ROLE" [--company-file PATH] [--max-words N] [--lang en|de] \
#       [--qa-bank PATH] [--out-file PATH]
#   ./write.sh --type cover_letter --jd-file PATH --company "NAME" --title "ROLE" \
#       [--company-file PATH] [--max-words N] [--lang en|de] [--qa-bank PATH] [--out-file PATH]
#
# --company-file: OPTIONAL extra grounding — the company's own self-description (About blurb,
# values, mission) as captured by the caller from the job listing / company page. Grounds
# "why us?" answers and letter hooks. Facts about the user still come only from the QA bank.
#
# --out-file: where to persist the final text. If the path ends in .pdf, the writer renders a
# one-page letter PDF instead (letter_template.html + headless Chrome with a throwaway profile,
# the cv-builder pattern — never touches the Chrome-Agent session). Any other extension = plain
# text bytes.
#
# Every `answered` draft additionally goes through a DE-AI-IFY polish pass (second model
# call, contract = STYLE_RULES.md next to this script): edit-only, facts frozen, same
# language. The pass can only improve or no-op — any failure keeps the original draft
# (see `polish` field). STYLE_RULES.md ships with the product; when it is missing the
# pass reports "skipped_no_rules" and the draft stands.
#
# Exit codes: 0 = answered, 2 = skip, 1 = error. Stdout is ALWAYS exactly one JSON object,
# never anything else (no progress lines) — the caller parses stdout as JSON.
#
# set -u to catch unset-var typos, pipefail so a broken pipe in a `cmd | python3` chain
# is visible. Deliberately NOT set -e: every failure path below is handled explicitly and
# must still emit a JSON envelope + the right exit code, which `set -e` would short-circuit.
set -u -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
# MULTI-001: user.env lives in the per-user data root; default = app dir = today's behavior.
DATA_ROOT="${JOBAPPLY_DATA:-$APP_DIR}"
CALL_TIMEOUT_SECS=180
# ONEAI-001: the one dispatch library — every model call below goes through its
# text_worker (the saved worker + model). Sourced, not executed, so this script can
# read what actually ran (TEXT_IDENTITY) for the envelope's "model" field.
WORKER_LIB="$APP_DIR/worker_lib.sh"
# MULTI-001 (Phase-1 follow-up): qa_bank.md is per-user data — it resolves under the
# data root (same pattern as app/lib/paths.py's QA_BANK_MD). Default = app dir = today's path.
DEFAULT_QA_BANK="$DATA_ROOT/qa_bank.md"
# ONEAI-001 / WRITER-001 (c): the polish rules ship with the product (rewritten from
# the personal per-user skill file that used to be referenced here).
STYLE_RULES="$SCRIPT_DIR/STYLE_RULES.md"
CHROME_BIN="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
LETTER_TEMPLATE="$SCRIPT_DIR/letter_template.html"
USER_ENV="$DATA_ROOT/user.env"

# --- scratch area for this invocation (prompt files, raw envelopes, stderr captures).
# Separate from the per-call cwd below — this one just holds working files, the per-call
# cwd exists purely so `claude` finds no project CLAUDE.md to auto-discover.
WORKROOT="$(mktemp -d "${TMPDIR:-/tmp}/writer_work.XXXXXX")" || {
  printf '{"status":"error","reason":"could not create scratch dir"}\n'
  exit 1
}
trap 'rm -rf "$WORKROOT"' EXIT

# --- output helper: always the single source of truth for what hits stdout.
# Builds the final envelope with python3/json.dumps (never hand-rolled string JSON) so
# arbitrary answer text — quotes, newlines, unicode — can never corrupt the envelope.
# Reads fields from env vars (W_*) rather than positional args: answer text can run to a
# few KB and env vars sidestep all shell quoting/escaping concerns entirely.
# ONEAI-001: when MODEL_ID is set (a model call was attempted), the envelope also
# carries "model": "<worker>/<model>" — additive, informational only; the caller acts
# on `status` alone.
emit_and_exit() {
  local status="$1" code="$2"
  W_STATUS="$status" W_MODEL="${MODEL_ID:-}" python3 - <<'PY'
import json
import os

status = os.environ["W_STATUS"]
obj = {"status": status}
model = os.environ.get("W_MODEL", "")
if model:
    obj["model"] = model
if status == "answered":
    obj["answer"] = os.environ.get("W_ANSWER", "")
    grounded_raw = os.environ.get("W_GROUNDED_IN", "")
    obj["grounded_in"] = [g for g in grounded_raw.split("\x1f") if g]
    obj["word_count"] = int(os.environ.get("W_WORD_COUNT", "0"))
    if os.environ.get("W_POLISH"):
        obj["polish"] = os.environ["W_POLISH"]
    if os.environ.get("W_EM_DASH_SCRUBBED"):
        obj["em_dash_scrubbed"] = True
    if os.environ.get("W_OUT_FILE"):
        obj["out_file"] = os.environ["W_OUT_FILE"]
else:
    obj["reason"] = os.environ.get("W_REASON", "")
print(json.dumps(obj))
PY
  exit "$code"
}

error_out() {
  # $1 = reason text
  W_REASON="$1" emit_and_exit "error" 1
}

# --- arg defaults ---
TYPE=""
QUESTION=""
JD_FILE=""
COMPANY_FILE=""
COMPANY=""
TITLE=""
MAX_WORDS=""
REQ_LANG=""
QA_BANK="$DEFAULT_QA_BANK"
OUT_FILE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --type) TYPE="${2:-}"; shift 2 ;;
    --question) QUESTION="${2:-}"; shift 2 ;;
    --jd-file) JD_FILE="${2:-}"; shift 2 ;;
    --company-file) COMPANY_FILE="${2:-}"; shift 2 ;;
    --company) COMPANY="${2:-}"; shift 2 ;;
    --title) TITLE="${2:-}"; shift 2 ;;
    --max-words) MAX_WORDS="${2:-}"; shift 2 ;;
    --lang) REQ_LANG="${2:-}"; shift 2 ;;
    --qa-bank) QA_BANK="${2:-}"; shift 2 ;;
    --out-file) OUT_FILE="${2:-}"; shift 2 ;;
    *) error_out "unknown argument: $1" ;;
  esac
done

# --- validation ---
if [[ "$TYPE" != "question" && "$TYPE" != "cover_letter" ]]; then
  error_out "--type must be 'question' or 'cover_letter'"
fi
if [[ -z "$COMPANY" ]]; then
  error_out "--company is required"
fi
if [[ -z "$TITLE" ]]; then
  error_out "--title is required"
fi
if [[ -z "$JD_FILE" || ! -s "$JD_FILE" ]]; then
  error_out "jd-file not found or empty: ${JD_FILE:-<none>}"
fi
# --company-file is optional, but if given it must exist (a typo'd path failing silently would
# just quietly degrade answer quality, which is worse than failing loudly here).
if [[ -n "$COMPANY_FILE" && ! -s "$COMPANY_FILE" ]]; then
  error_out "company-file not found or empty: $COMPANY_FILE"
fi
if [[ "$TYPE" == "question" && -z "$QUESTION" ]]; then
  error_out "--question is required for --type question"
fi
if [[ -n "$REQ_LANG" && "$REQ_LANG" != "en" && "$REQ_LANG" != "de" ]]; then
  error_out "--lang must be 'en' or 'de'"
fi
if [[ -n "$MAX_WORDS" && ! "$MAX_WORDS" =~ ^[0-9]+$ ]]; then
  error_out "--max-words must be a positive integer"
fi
# qa_bank check is spelled out by name in the contract: this is the one failure mode the
# caller (apply agent) is expected to hit routinely while the real bank is being authored.
if [[ ! -s "$QA_BANK" ]]; then
  error_out "qa_bank not found: $QA_BANK"
fi
if [[ ! -s "$SCRIPT_DIR/WRITER.md" ]]; then
  error_out "WRITER.md not found next to write.sh: $SCRIPT_DIR/WRITER.md"
fi
# user.env (name used in "in first person as X" prompts + the letter PDF header) is
# generated by setup/render_templates.py from profile.yaml — no fallback to a
# hard-coded personal name.
if [[ ! -s "$USER_ENV" ]]; then
  error_out "user.env not found: $USER_ENV (run setup/render_templates.py first)"
fi
# shellcheck disable=SC1091
source "$USER_ENV"
if [[ -z "${USER_FIRST_NAME:-}" || -z "${USER_FULL_NAME:-}" ]]; then
  error_out "$USER_ENV is missing USER_FIRST_NAME/USER_FULL_NAME (re-run setup/render_templates.py)"
fi
# ONEAI-001: the dispatch library must exist — every model call goes through it.
if [[ ! -s "$WORKER_LIB" ]]; then
  error_out "worker_lib.sh not found next to write.sh: $WORKER_LIB"
fi
# shellcheck disable=SC1090
. "$WORKER_LIB"
# ONEAI-001 (2026-12-10): the usage split by part — every model call below is the
# WRITER's, so text_worker's usage line (output/text_usage.ndjson, one JSON object
# per call: at/part/worker/model/input/output/cache_read/cache_create/cost_usd)
# carries part="writer" (the library's default is "text"). An operator-set
# WORKER_LIB_TEXT_PART wins, exactly like WORKER_LIB_TEXT_TIMEOUT above.
export WORKER_LIB_TEXT_PART="${WORKER_LIB_TEXT_PART:-writer}"
# The writer's cap stays this script's knob: an operator-set WORKER_LIB_TEXT_TIMEOUT
# wins, otherwise CALL_TIMEOUT_SECS (180 s, unchanged since MULTI-001) feeds text_worker.
export WORKER_LIB_TEXT_TIMEOUT="${WORKER_LIB_TEXT_TIMEOUT:-$CALL_TIMEOUT_SECS}"
# The identity of what answered, filled by run_model_call from text_worker's
# TEXT_IDENTITY ("<worker>/<model>"); empty until the first model call is attempted.
MODEL_ID=""

# --- defaults that depend on --type ---
if [[ -z "$MAX_WORDS" ]]; then
  if [[ "$TYPE" == "cover_letter" ]]; then MAX_WORDS=250; else MAX_WORDS=120; fi
fi
if [[ "$TYPE" == "question" ]]; then
  REQUEST_TEXT="Question to answer, in first person as $USER_FIRST_NAME: \"$QUESTION\""
else
  REQUEST_TEXT="Write the cover letter."
fi
if [[ -n "$REQ_LANG" ]]; then
  if [[ "$REQ_LANG" == "de" ]]; then LANG_NAME="German"; else LANG_NAME="English"; fi
  LANG_INSTRUCTION="Write the answer in $LANG_NAME ONLY. This is an explicit override of the caller — follow it even if the job description below is in a different language."
else
  LANG_INSTRUCTION="Match the job description's language exactly (English if the JD is in English, German if the JD is in German), per your contract above."
fi

# --- assemble the one prompt: WRITER.md + QA bank + JD + request + constraints.
# Each section is written with printf '%s' so bank/JD/question TEXT is never treated as a
# format string (a stray % in a job description must not corrupt printf).
PROMPT_FILE="$WORKROOT/prompt.txt"
build_prompt() {
  # $1 = extra instruction appended at the very end (used by the retry paths below), or ""
  local extra="$1"
  {
    cat "$SCRIPT_DIR/WRITER.md"
    printf '\n=== QA BANK ===\n'
    cat "$QA_BANK"
    printf '\n=== JOB DESCRIPTION (%s / %s) ===\n' "$COMPANY" "$TITLE"
    cat "$JD_FILE"
    if [[ -n "$COMPANY_FILE" ]]; then
      printf '\n=== COMPANY CONTEXT (the company'"'"'s own self-description, captured from its listing/page) ===\n'
      cat "$COMPANY_FILE"
    fi
    printf '\n=== REQUEST ===\n%s\n' "$REQUEST_TEXT"
    printf '\nConstraints: maximum %s words. %s\n' "$MAX_WORDS" "$LANG_INSTRUCTION"
    if [[ -n "$extra" ]]; then
      printf '\n%s\n' "$extra"
    fi
  }
}

# --- ONE model call (ONEAI-001): text_worker (worker_lib.sh, sourced above) runs the
# user's SAVED worker + model tool-less — the SAME knobs the application round runs —
# and prints ONLY the plain reply text on stdout (rc 0) or ONE scrubbed
# "[text] FAILED (<worker>/<model>): <reason>" line on stderr (rc 65) or refuses
# (rc 64). The timeout cap (WORKER_LIB_TEXT_TIMEOUT, default 180 s), the fresh temp
# cwd outside the repo, the pi sandbox (empty agent dir, no tools/MCP/extensions/
# skills/prompt templates/context files/themes, no session, default text mode), the
# stdin-prompt delivery (a ~40 KB prompt never rides the command line) and the key
# scrub are owned there.
#
# Called IN-PROCESS with redirections (never inside a command substitution), so
# TEXT_IDENTITY — the "<worker>/<model>" the argv was built for — survives into this
# script's globals and lands in the envelope's "model" field. Its stderr (the FAILED
# line, the keys-loaded log) flows to this script's stderr for the operator.
run_model_call() {
  # $1 = prompt file. Sets MODEL_RC, MODEL_REPLY (the plain reply text, rc 0 only)
  # and MODEL_ID — in THIS shell when called at top level (the polish pass), but only
  # in the subshell's copy when called inside call_and_parse's command substitution;
  # the identity also lands in WORKROOT/last_identity.txt so the parent can read it
  # back for the envelope's "model" field (sync_model_identity below).
  local outfile="$WORKROOT/reply_$$_$RANDOM.txt"
  TEXT_IDENTITY=""
  text_worker < "$1" > "$outfile"
  MODEL_RC=$?
  MODEL_ID="${TEXT_IDENTITY:-}"
  printf '%s' "$MODEL_ID" > "$WORKROOT/last_identity.txt"
  MODEL_REPLY=""
  if [[ "$MODEL_RC" -eq 0 ]]; then
    MODEL_REPLY="$(<"$outfile")"
  fi
  return 0
}

# Read the identity of the last model call back after a command-substitution call
# (call_and_parse): the subshell's MODEL_ID is gone, the file run_model_call wrote is
# not. Empty when no call was attempted (validation errors) or the call was refused
# before the argv was built — the envelope then carries no "model" field.
sync_model_identity() {
  MODEL_ID=""
  [[ -s "$WORKROOT/last_identity.txt" ]] && MODEL_ID="$(<"$WORKROOT/last_identity.txt")"
  return 0
}

# --- parse the model's REPLY TEXT (worker_lib.sh text returns it plain, fences and
# all) as JSON — python3, not jq, so a shape problem prints a real message instead
# of jq's terser errors. Prints the parsed inner object as compact JSON on success.
# Exit codes: 0 = parsed cleanly; 1 = not valid JSON or missing the 'status' field
# (the caller retries ONCE with a firmer instruction). The model call itself failing
# is run_model_call's MODEL_RC — not something a retry can fix.
parse_reply_json() {
  # $1 = the reply text
  W_REPLY="$1" python3 - <<'PY'
import json
import os
import sys

t = os.environ.get("W_REPLY", "").strip()
if t.startswith("```"):
    lines = t.split("\n")
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    t = "\n".join(lines).strip()
try:
    obj = json.loads(t)
except Exception as exc:
    print("model text is not valid JSON: {}".format(exc), file=sys.stderr)
    sys.exit(1)
if not isinstance(obj, dict) or "status" not in obj:
    print("model JSON missing a 'status' field", file=sys.stderr)
    sys.exit(1)
print(json.dumps(obj))
PY
}

# --- like parse_reply_json, but for the polish pass: the payload is PLAIN TEXT (the
# edited draft), not JSON. Strips optional code fences and prints the text. An empty
# payload is not an error here — the caller's non-empty check decides. Defined at top
# level like parse_reply_json — a heredoc containing backtick fences must NOT sit
# inside a $(...) substitution (bash's $() scanner trips on the backticks).
parse_reply_text() {
  # $1 = the reply text
  W_REPLY="$1" python3 - <<'PY'
import os

t = os.environ.get("W_REPLY", "").strip()
if t.startswith("```"):
    lines = t.split("\n")
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    t = "\n".join(lines).strip()
print(t, end="")
PY
}

# --- run one full call+parse attempt, with the ONE built-in retry the contract calls for
# when the model's text isn't parseable JSON. Sets RESULT_JSON on success (echoed via
# stdout capture by the caller) and returns 0/1/2: 0 = parsed cleanly, 2 = the model call
# itself failed (run_model_call's MODEL_RC — the [text] FAILED line already went to
# stderr), 1 = the model's text was unparseable after the one retry.
call_and_parse() {
  # $1 = prompt file to send
  local promptfile="$1"
  local parsed rc

  run_model_call "$promptfile"
  if [[ $MODEL_RC -ne 0 ]]; then
    return 2
  fi
  parsed="$(parse_reply_json "$MODEL_REPLY")"
  rc=$?
  if [[ $rc -eq 0 ]]; then
    printf '%s' "$parsed"
    return 0
  fi

  # rc == 1: unparseable model text — ONE retry with a firmer instruction appended.
  local retry_prompt="$WORKROOT/retry_prompt_$$_$RANDOM.txt"
  {
    cat "$promptfile"
    printf '\nOutput ONLY the raw JSON object, no fences, no commentary.\n'
  } > "$retry_prompt"

  run_model_call "$retry_prompt"
  if [[ $MODEL_RC -ne 0 ]]; then
    return 2
  fi
  parsed="$(parse_reply_json "$MODEL_REPLY")"
  rc=$?
  if [[ $rc -eq 0 ]]; then
    printf '%s' "$parsed"
    return 0
  fi
  return 1
}

# --- first attempt ---
build_prompt "" > "$PROMPT_FILE"
RESULT_JSON="$(call_and_parse "$PROMPT_FILE")"
CALL_RC=$?
sync_model_identity
if [[ $CALL_RC -eq 2 ]]; then
  error_out "model call failed (the [text] FAILED line on stderr says why)"
fi
if [[ $CALL_RC -eq 1 ]]; then
  error_out "unparseable model output"
fi

# --- pull fields out of the model's JSON with python3 (keeps this bash script free of
# ad-hoc JSON-in-bash parsing) ---
read_field() {
  # $1 = field name; prints the field as-is (empty string if absent/non-string)
  W_JSON="$RESULT_JSON" W_FIELD="$1" python3 - <<'PY'
import json
import os

obj = json.loads(os.environ["W_JSON"])
val = obj.get(os.environ["W_FIELD"], "")
print(val if isinstance(val, str) else "")
PY
}

MODEL_STATUS="$(read_field status)"

if [[ "$MODEL_STATUS" == "skip" ]]; then
  MODEL_REASON="$(read_field reason)"
  [[ -z "$MODEL_REASON" ]] && MODEL_REASON="model returned skip with no reason"
  W_REASON="$MODEL_REASON" emit_and_exit "skip" 2
fi

if [[ "$MODEL_STATUS" != "answered" ]]; then
  error_out "model returned unexpected status: ${MODEL_STATUS:-<empty>}"
fi

ANSWER_TEXT="$(read_field answer)"
if [[ -z "${ANSWER_TEXT// /}" ]]; then
  error_out "model returned status=answered with an empty answer"
fi

# grounded_in is an array, not a plain string field — pull it separately, joined on a
# control character that will never appear in a short pointer phrase.
GROUNDED_IN_JOINED="$(W_JSON="$RESULT_JSON" python3 - <<'PY'
import json
import os

obj = json.loads(os.environ["W_JSON"])
items = obj.get("grounded_in") or []
if isinstance(items, list):
    print("\x1f".join(str(i) for i in items), end="")
PY
)"

# --- DE-AI-IFY POLISH PASS ---
# Second model call: the shipped STYLE_RULES.md edits the draft (dash habits,
# antithesis, tricolons, hedging, connective tissue) without touching facts. Edit-only
# by construction: this call never sees the QA bank or the JD — only the draft plus the
# style contract — so it CANNOT introduce a fact the draft didn't already contain.
# Any failure keeps the original draft: the pass can improve or no-op, never block.
# The rules ship with the product (STYLE_RULES.md next to this script); missing file →
# "skipped_no_rules" (the draft stands unpolished).
POLISH_STATE=""
if [[ -s "$STYLE_RULES" ]]; then
  POLISH_PROMPT="$WORKROOT/polish_prompt.txt"
  {
    printf 'You are editing a short job-application text written by %s so it reads as natural human writing. Apply this style contract:\n\n' "$USER_FULL_NAME"
    cat "$STYLE_RULES"
    printf '\n=== HARD RULES (these override the contract above wherever they conflict) ===\n'
    printf -- '- EDIT ONLY: do not add, remove, or change any fact, number, product name, employer, date, or claim.\n'
    printf -- '- ZERO em dashes (U+2014) and ZERO en dashes (U+2013) in the output. This is stricter than the contract above and absolute.\n'
    printf -- '- Keep the SAME language as the input text (a German text stays German).\n'
    printf -- '- Maximum %s words. No markdown, no bullets: plain paragraphs separated by blank lines only.\n' "$MAX_WORDS"
    printf -- '- Output ONLY the edited text. No preamble, no notes, no flags to %s, no JSON, no code fences. If the text needs no changes, output it unchanged.\n' "$USER_FIRST_NAME"
    printf '\n=== TEXT TO EDIT ===\n'
    printf '%s\n' "$ANSWER_TEXT"
  } > "$POLISH_PROMPT"
  run_model_call "$POLISH_PROMPT"
  POLISHED_TEXT="$(parse_reply_text "$MODEL_REPLY")"
  if [[ $MODEL_RC -eq 0 && -n "${POLISHED_TEXT// /}" ]]; then
    # Sanity: an edit pass returns roughly the same amount of text. A collapse to under
    # half the draft's words means the model commented or refused instead of editing.
    DRAFT_WORDS="$(W_TEXT="$ANSWER_TEXT" python3 -c 'import os; print(len(os.environ["W_TEXT"].split()))')"
    POLISHED_WORDS="$(W_TEXT="$POLISHED_TEXT" python3 -c 'import os; print(len(os.environ["W_TEXT"].split()))')"
    if [[ "$POLISHED_WORDS" -ge $((DRAFT_WORDS / 2)) ]]; then
      ANSWER_TEXT="$POLISHED_TEXT"
      POLISH_STATE="applied"
    else
      POLISH_STATE="rejected_collapsed"
    fi
  else
    POLISH_STATE="failed_kept_draft"
  fi
else
  POLISH_STATE="skipped_no_rules"
fi

# --- EM-DASH / EN-DASH GUARD ---
# Checked with python3 on the actual unicode codepoints (U+2014, U+2013) rather than a
# grep byte-match, since macOS grep has no reliable \x-style unicode class support.
has_dashes() {
  W_TEXT="$1" python3 -c '
import os
t = os.environ["W_TEXT"]
print("yes" if ("—" in t or "–" in t) else "no")
'
}

EM_DASH_SCRUBBED=""
if [[ "$(has_dashes "$ANSWER_TEXT")" == "yes" ]]; then
  RETRY_PROMPT_FILE="$WORKROOT/em_dash_retry_prompt.txt"
  build_prompt "Your previous draft contained em/en dashes. Rewrite it with zero em dashes and zero en dashes." > "$RETRY_PROMPT_FILE"
  RETRY_RESULT_JSON="$(call_and_parse "$RETRY_PROMPT_FILE")"
  RETRY_RC=$?
  if [[ $RETRY_RC -eq 0 ]]; then
    RETRY_STATUS="$(W_JSON="$RETRY_RESULT_JSON" python3 -c 'import json,os; print(json.loads(os.environ["W_JSON"]).get("status",""))')"
    if [[ "$RETRY_STATUS" == "answered" ]]; then
      RETRY_ANSWER="$(W_JSON="$RETRY_RESULT_JSON" python3 -c 'import json,os; a=json.loads(os.environ["W_JSON"]).get("answer",""); print(a if isinstance(a,str) else "")')"
      if [[ -n "${RETRY_ANSWER// /}" ]]; then
        ANSWER_TEXT="$RETRY_ANSWER"
        GROUNDED_IN_JOINED="$(W_JSON="$RETRY_RESULT_JSON" python3 - <<'PY'
import json
import os

obj = json.loads(os.environ["W_JSON"])
items = obj.get("grounded_in") or []
if isinstance(items, list):
    print("\x1f".join(str(i) for i in items), end="")
PY
)"
      fi
    fi
  fi
  # still present after the retry (or the retry itself failed/skip'd) → mechanical scrub.
  if [[ "$(has_dashes "$ANSWER_TEXT")" == "yes" ]]; then
    # \s*—\s* -> ", " (not a bare replace: "x — y" must become "x, y", never "x ,  y");
    # en dash collapses to a plain hyphen so ranges like "2019 – 2022" stay ranges.
    ANSWER_TEXT="$(W_TEXT="$ANSWER_TEXT" python3 -c '
import os
import re
t = os.environ["W_TEXT"]
t = re.sub(r"\s*—\s*", ", ", t)
t = re.sub(r"\s*–\s*", "-", t)
print(t, end="")
')"
    EM_DASH_SCRUBBED="1"
  fi
fi

WORD_COUNT="$(W_TEXT="$ANSWER_TEXT" python3 -c 'import os; print(len(os.environ["W_TEXT"].split()))')"

# --- letter PDF renderer (cv-builder's proven pattern: headless Chrome with a throwaway
# temp profile — no CDP, so it can never collide with the Chrome-Agent session — plus the
# same poll-then-kill watchdog shape as worker_lib.sh's text watcher, because headless Chrome does NOT
# self-exit after --print-to-pdf and an orphaned watcher must never hold stdout open).
render_letter_pdf() {
  # $1 = destination .pdf; renders $ANSWER_TEXT through letter_template.html, filling
  # {{user_full_name}} / {{contact_line}} from user.env. CONTACT_LINE is optional
  # (only written when profile.yaml has a location — see setup/render_templates.py);
  # an empty value just renders an empty sub-line under the name.
  local pdf="$1"
  [[ -s "$LETTER_TEMPLATE" ]] || { echo "letter_template.html missing" >&2; return 1; }
  [[ -x "$CHROME_BIN" ]] || { echo "Chrome not found: $CHROME_BIN" >&2; return 1; }
  local html="$WORKROOT/letter.html"
  W_TEXT="$ANSWER_TEXT" W_TEMPLATE="$LETTER_TEMPLATE" W_HTML="$html" \
  W_NAME="$USER_FULL_NAME" W_CONTACT="${CONTACT_LINE:-}" python3 - <<'PY' || return 1
import html as H
import os

text = os.environ["W_TEXT"]
with open(os.environ["W_TEMPLATE"], encoding="utf-8") as fh:
    tpl = fh.read()
paras = [p.strip() for p in text.split("\n\n") if p.strip()]
body = "\n".join("<p>{}</p>".format(H.escape(p).replace("\n", "<br>")) for p in paras)
tpl = tpl.replace("{{user_full_name}}", H.escape(os.environ["W_NAME"]))
tpl = tpl.replace("{{contact_line}}", H.escape(os.environ["W_CONTACT"]))
with open(os.environ["W_HTML"], "w", encoding="utf-8") as fh:
    fh.write(tpl.replace("{{BODY}}", body))
PY
  rm -f "$pdf"
  "$CHROME_BIN" --headless --disable-gpu --no-pdf-header-footer --no-first-run \
    --no-default-browser-check --hide-scrollbars --user-data-dir="$WORKROOT/chrome_profile" \
    --print-to-pdf="$pdf" "file://$html" >"$WORKROOT/chrome_render.log" 2>&1 &
  local cpid=$!
  (
    waited=0
    while kill -0 "$cpid" 2>/dev/null && [[ $waited -lt 25 ]]; do
      sleep 1
      waited=$((waited + 1))
    done
    kill -9 "$cpid" 2>/dev/null
  ) >/dev/null 2>&1 &
  local kpid=$!
  wait "$cpid" 2>/dev/null
  kill "$kpid" 2>/dev/null
  wait "$kpid" 2>/dev/null
  [[ -s "$pdf" ]]
}

OUT_FILE_WRITTEN=""
if [[ -n "$OUT_FILE" ]]; then
  OUT_DIR="$(dirname "$OUT_FILE")"
  mkdir -p "$OUT_DIR" || error_out "could not create out-file dir: $OUT_DIR"
  if [[ "$OUT_FILE" == *.pdf ]]; then
    if render_letter_pdf "$OUT_FILE"; then
      OUT_FILE_WRITTEN="$OUT_FILE"
    else
      error_out "pdf render failed: $OUT_FILE (see $WORKROOT/chrome_render.log before cleanup)"
    fi
  elif printf '%s' "$ANSWER_TEXT" > "$OUT_FILE"; then
    OUT_FILE_WRITTEN="$OUT_FILE"
  else
    error_out "could not write --out-file: $OUT_FILE"
  fi
fi

W_ANSWER="$ANSWER_TEXT" \
W_GROUNDED_IN="$GROUNDED_IN_JOINED" \
W_WORD_COUNT="$WORD_COUNT" \
W_POLISH="$POLISH_STATE" \
W_EM_DASH_SCRUBBED="$EM_DASH_SCRUBBED" \
W_OUT_FILE="$OUT_FILE_WRITTEN" \
emit_and_exit "answered" 0
