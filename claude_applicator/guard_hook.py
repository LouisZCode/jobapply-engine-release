#!/usr/bin/env python3
"""PreToolUse guard for unattended job-pipeline workers (LOOP-003 / applicator).

Wired in <repo>/.claude/settings.json; runs before EVERY tool call of every claude
session in this repo — including `claude -p ... --dangerously-skip-permissions`
workers, which skip permission PROMPTS but still execute hooks. Armed ONLY when the
launching wrapper exports JOBAPPLY_GUARD=1 (run_scheduled.sh / run_mail_agent.sh);
interactive human sessions have no such var and pass straight through.

Policy (deterministic enforcement of the CLAUDE.md "report, don't fix" contract):
  - no edits/writes to config or code (.mcp.json, settings.json, run_config.txt,
    profile.yaml, schema.sql, CLAUDE.md, MAIL_AGENT.md, qa_bank.md, any *.sh/*.py/
    *.plist) — workers write only under output/ and /tmp
  - applications.db: SELECT and plain INSERT only — no ALTER/CREATE/DROP/UPDATE/
    DELETE/REPLACE, via the sqlite3 CLI or the sqlite MCP server; no rm/mv of the
    DB file or the backups dir
  - no printing of the secrets the worker was given (BRAIN-001c): its environment
    keys, the key store (keys.json) and the mail credentials (credentials.json,
    token*.json) — keys stay in the environment
  - no driving Chrome by script (BROWSER-001, owner rule 2026-12-03): the application
    goes through the playwright MCP tools (mcp__playwright__browser_*), never a bash
    command or written script that reaches Chrome directly; such a deny starts with
    "BROWSER-001:" (the pi adapter aborts the run on that prefix) and, when the wrapper
    set JOBAPPLY_BROWSER_REPORT, appends one BLOCKED line for the wrapper to stop on
  - no page actions through page scripts (BROWSER-002, owner pick 2026-12-12, p1):
    browser_evaluate is read-only — clicks, typing, option picks and value setting in
    the evaluated function deny; browser_run_code_unsafe is blocked outright
  - mechanical click-stop (BROWSER-002): after 2 consecutive browser_click timeouts
    every further browser_* call denies with "RED FLAG: BROWSER_CLICK ..." and one
    BLOCKED line carrying that literal lands in JOBAPPLY_BROWSER_REPORT — the file the
    wrappers grep (browser_stop_reason) to stop the round even if the model ignores
    the instruction; the counter lives in a small per-round state file next to it
  - no account creation / third-party sign-in (ACCOUNT-001, owner pick 2026-12-13):
    a browser_click (or type/fill_form) whose element name is a sign-up / register /
    "join now" / "Continue|Sign in|Log in|Apply with Google|LinkedIn|Apple|..."
    button (EN + DE + ES) denies — the worker skips the job
    (skipped_account_required) and continues with the next; LinkedIn's own Easy
    Apply / Apply / Submit application / Next / Review stay allowed
  - the language stamp gates the apply (LANG-001, owner pick 2026-12-13): when the
    wrapper exported JOBAPPLY_POSTING_LANGUAGES (empty/unset = gate off), any tool
    call that writes an `APPLY START: job_id=<id>` line or inserts into applications
    for <id> needs the job_language.py stamp at
    <JOBAPPLY_DATA>/output/lang_checks/<id>.json (verdict pass, or unclear with
    verdict_worker pass); skip denies, a missing stamp says to run the checker
  - the suppression rules of CLAUDE.template.md steps 2/4.2 are enforced in code at
    INSERT time (PORT-001 B2, owner approved 2026-12-13): a plain INSERT INTO
    applications (sqlite MCP write_query AND the sqlite3 CLI) is checked against the
    DB it targets — opened READ-ONLY, never written — and denied when the row would
    duplicate a job_id, re-apply to a company that interviewed-and-rejected us inside
    the reapply cooldown, land on a company mid-process (active pipeline), sit on the
    manual blocklist, feed a ghost company, or repost the same role inside the
    duplicate-posting window — each deny naming the run-log marker the template
    already uses for that case (dedup_violation / skipped_reapply_cooldown /
    skipped_active_pipeline / skipped_blocklist / skipped_ghost /
    skipped_duplicate_posting) and telling the worker to log it and continue. Every
    check fails OPEN: an unparsable payload, a missing (first-run) or locked DB, an
    unreadable profile.yaml/run_config.txt or a missing knob means no enforcement,
    never a deny on guessed defaults
  - the DB is reached ONLY through the sqlite tool or the sqlite3 CLI (PORT-001 B2 /
    LIVE-002 item 2, the TL-059 bypass closure): a Bash command naming applications.db
    that also runs a code-executing program (python heredoc/-c/script, node, ruby,
    perl, deno, bun, …) denies — reads included — as does redirecting/truncating the
    DB file, and a written script file whose content touches the DB (names
    applications.db or imports/uses the sqlite3 module) denies at WRITE time, so the
    later `python3 /tmp/x.py` finds no file; a plain applications INSERT inside a
    written script gets the same suppression checks (closes sqlite3 `.read <file>`)
  - EXACTLY ONE UPDATE shape is allowed (PORT-001 B1, owner approved 2026-12-13):
    the pending-row finalise of CLAUDE.template.md steps 4.7/4.8 — `UPDATE
    applications SET <all six columns> WHERE job_id='<id>' AND status='pending'`
    (see the B1 section below) — on the sqlite MCP write_query AND the sqlite3 CLI
    paths; every other UPDATE/DELETE denies exactly as before
  - in an armed APPLY-role worker session the applications table is written ONLY
    through record.py (DBTOOL-001, owner pick 2026-12-13, Proposal-1): when the
    wrapper exported JOBAPPLY_ROLE=apply (run_scheduled.sh / apply_one.sh — routine),
    every direct applications write — a sqlite MCP INSERT, the B1 finalise UPDATE, a
    sqlite3 CLI INSERT/UPDATE, and an applications INSERT carried in written script
    content — denies with the record.py pointer; application_events writes and all
    reads stay as before. The role marker is opt-in: the mail agent
    (JOBAPPLY_ROLE=mail) and every UNSET role keep today's behaviour byte-identical.
    The rules record.py itself enforces live in db_rules.py (one implementation for
    the guard and the tool); this guard keeps its INSERT check as the second line
    of defence on any path still allowed. ONE narrow allowance is carved out of the
    B2 bypass rule: `python3 record.py ...` / `python3 <engine dir>/record.py ...`
    stays allowed even next to an applications.db name (record.py resolves the DB
    from JOBAPPLY_DATA — its command line needs no DB name; the allowance covers
    exactly that script path — no -c, no -m, no heredoc/stdin, no flags, no other
    script)
  - uploads only from the two folders the browser tool may read (CVUPLOAD-001): in an
    armed APPLY-role session a browser_file_upload whose `paths` (symlinks resolved) are
    not all inside <JOBAPPLY_DATA>/output/uploads/ (the CV the wrapper copied there with
    prepare_uploads.py) or <JOBAPPLY_DATA>/output/cover_letters/ (the writer's letters)
    denies with the folder names; a call with no paths (cancelling the file chooser)
    stays allowed
  - `cards.py done` (ANY-USER-001 C3) takes the page's decisions as free text on
    stdin: exactly that command with a QUOTED heredoc passes, so a reason such as
    "needs puppeteer" or "Sr. -> set" is never read as a command (the shell expands
    and runs nothing inside a quoted heredoc); anything before or after it, another
    script or an unquoted heredoc gets every check as usual
  - finishing prepared applications is the user's (ANY-USER-001 C4): a Bash command or
    written script that names prepared_actions.py, or JOBAPPLY_APPROVED_JOB (only the
    wrapper sets it), denies
Deny = exit 2; stderr becomes the tool-call error the worker sees.
This is a guardrail against ACCIDENTAL self-modification, not a security sandbox.
"""
import json
import os
import re
import sys
import time

if os.environ.get("JOBAPPLY_GUARD") != "1":
    sys.exit(0)

try:
    hook = json.load(sys.stdin)
except Exception:
    sys.exit(0)

# The engine directory this script lives in — the stamp path's fallback root
# (LANG-001; with JOBAPPLY_DATA set the stamp lives under <data>/output instead).
_ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))

# DBTOOL-001: the row rules (language stamp + suppression) live in db_rules.py —
# one implementation for the guard AND record.py. Import from this script's own
# directory whatever the caller's CWD is.
try:
    import db_rules
except ImportError:  # the hook is run from another CWD: put this dir on sys.path
    sys.path.insert(0, _ENGINE_DIR)
    import db_rules

tool = hook.get("tool_name") or ""
tin = hook.get("tool_input") or {}


def deny(reason):
    sys.stderr.write(
        "GUARD BLOCKED: {}. Per the contract, do not retry another way - "
        "write an 'ISSUE:' line describing the problem to your run log and "
        "continue.\n".format(reason)
    )
    sys.exit(2)


PROTECTED = re.compile(
    r"(\.mcp\.json|settings(\.local)?\.json|run_config\.txt|profile\.yaml"
    r"|schema\.sql|CLAUDE\.md|MAIL_AGENT\.md|qa_bank\.md|MEMORY\.md"
    r"|browser_\w+_init\.js|jobapply-guard\.ts"  # the Submit block and the guard's own adapter
    r"|[\w.-]+\.(sh|py|plist)\b)",
    re.IGNORECASE,
)


def path_protected(p):
    p = p or ""
    if "/output/" in p or p.startswith("output/") or p.startswith("/tmp/") or p.startswith("/private/tmp/"):
        return False
    return bool(PROTECTED.search(p))


# --- BRAIN-001c: secrets stay sealed -------------------------------------------------
# The worker's environment carries the user's API keys; no Bash command may print
# them, and neither the key store nor the mail credentials may be read back.

_SECRET_VAR_RE = re.compile(
    r"\$[A-Za-z0-9_]*(?:KEY|TOKEN|SECRET)[A-Za-z0-9_]*"        # $ZAI_API_KEY
    r"|\$\{[A-Za-z0-9_]*(?:KEY|TOKEN|SECRET)[A-Za-z0-9_]*\}"   # ${ZAI_API_KEY}
)
_SECRET_FILE_RE = re.compile(r"keys\.json|credentials\.json|token[\w.-]*\.json")
_SECRET_READER_RE = re.compile(r"\b(?:cat|less|more|head|tail|grep|strings|python\w*)\b")


def reveals_secrets(cmd):
    """True when a Bash command could print what the worker was given:
      - `printenv` (any form prints stored values);
      - a bare `env` or `set`, or one piped into something, and `export -p` /
        `declare -p` — the environment-dumping forms (`env VAR=x utility` runs a
        utility and dumps nothing, so that one passes);
      - `echo`/`printf` in a command that references a variable whose name contains
        KEY/TOKEN/SECRET ($VAR and ${VAR} forms);
      - a file reader (cat/less/more/head/tail/grep/strings/python*) in a command
        that also names the key store (keys.json) or the mail credentials
        (credentials.json, token*.json).
    Deliberately coarse: a guard blocks first and asks no questions."""
    if re.search(r"\bprintenv\b", cmd):
        return True
    # `env`/`set` alone or piped: split on the shell separators — a segment that is
    # exactly the word is the dump form (a pipe just ends that segment early).
    for seg in re.split(r"[;|&()\n]", cmd):
        if seg.strip() in ("env", "set"):
            return True
    if re.search(r"\b(?:export|declare)\s+-p\b", cmd):
        return True
    if re.search(r"\b(?:echo|printf)\b", cmd) and _SECRET_VAR_RE.search(cmd):
        return True
    if _SECRET_READER_RE.search(cmd) and _SECRET_FILE_RE.search(cmd):
        return True
    return False


# --- BROWSER-001: no browser-by-script (owner rule, circuit breaker) -----------------
# "The application must use the playwright tool from now on, not a script; a scripted
# run is stopped and reported." In TL-006/TL-011 the Z.ai (pi) worker had no browser
# tool declared and drove the user's Chrome with hand-rolled CDP scripts over bash
# (curl 127.0.0.1:92xx/json, websocket scripts). Each entry below is one shape of
# that accident. Checked against Bash commands AND against the content of written
# script files (.py/.js/.mjs/.ts/.sh, or a shebang) — the routine's report/log files
# (.md etc.) stay exempt so it can still quote a blocked command in its report. Plain
# curl to other hosts, sqlite3, date, cat/grep on logs all pass.

_BROWSER_PATTERNS = [
    # DevTools HTTP endpoint on the CDP port — the TL-006 curl shape (92xx ports only,
    # so other local services and remote hosts pass).
    (r"(?:127\.0\.0\.1|localhost):92\d\d", 0, "CDP port URL"),
    # The CDP port variable reaching into a command ($VAR / ${VAR}, even unterminated).
    (r"\$\{?JOBAPPLY_CDP_PORT", 0, "CDP port variable"),
    # The DevTools HTTP inspection endpoints.
    (r"/json/(?:version|list|new)\b", 0, "DevTools /json endpoint"),
    # A DevTools target path (page or browser websocket endpoint).
    (r"devtools/(?:page|browser)\b", 0, "DevTools target path"),
    # A raw DevTools websocket to the local machine.
    (r"ws://(?:127\.0\.0\.1|localhost)", 0, "raw DevTools websocket"),
    # The node CDP client library.
    (r"chrome-remote-interface", re.IGNORECASE, "chrome-remote-interface"),
    # The node browser-automation library.
    (r"puppeteer", re.IGNORECASE, "puppeteer"),
    # Attach-to-Chrome calls (both spellings; these are case-sensitive API names).
    (r"connect_over_cdp|connectOverCDP", 0, "connectOverCDP"),
    # Raw DevTools protocol domain commands.
    (r"Runtime\.evaluate|Page\.navigate", 0, "raw CDP command"),
    # Launching Chrome with its debug port.
    (r"--remote-debugging-port", 0, "Chrome remote-debugging port"),
    # The repo's own Chrome launcher — launches Chrome, not for workers.
    (r"launch_chrome\.sh", 0, "launch_chrome.sh"),
    # AppleScript driving Chrome (osascript and Google Chrome in one command/script).
    (r"\bosascript\b[\s\S]*\bgoogle\s*chrome\b"
     r"|\bgoogle\s*chrome\b[\s\S]*\bosascript\b", re.IGNORECASE,
     "AppleScript driving Chrome"),
    # A python playwright import — browser work goes through the MCP tools, not a
    # private playwright install (covers `from playwright.sync_api import ...`).
    (r"\bimport\s+playwright\b|\bfrom\s+playwright\b", re.IGNORECASE,
     "python playwright import"),
    # A node playwright import (require / ESM `from` / dynamic import).
    (r"\brequire\s*\(\s*[\"']playwright[\"']\s*\)"
     r"|\bfrom\s+[\"']playwright[\"']"
     r"|\bimport\s*\(\s*[\"']playwright[\"']", re.IGNORECASE,
     "node playwright import"),
    # The playwright CLI or its MCP server run by hand over npx.
    (r"\bnpx\s+(?:-[a-z]+\s+)*(?:@playwright/mcp|playwright)\b", re.IGNORECASE,
     "playwright CLI by hand"),
    # The playwright MCP package outside the registered server (only the extension
    # may reference it, and the guard never scans the extension).
    (r"@playwright/mcp", 0, "playwright MCP run by hand"),
]
_BROWSER_PATTERNS = [(re.compile(p, f), label) for p, f, label in _BROWSER_PATTERNS]

_BROWSER_DENY = (
    "BROWSER-001: Driving Chrome by script is not allowed. Use the playwright "
    "browser tools (mcp__playwright__browser_*). If they do not work, append "
    "`RED FLAG: BROWSER_TOOL <what failed>` to the run log and end the run."
)

# Written script files whose CONTENT gets the browser-by-script scan (see above).
_SCRIPT_FILE = re.compile(r"\.(?:py|js|mjs|cjs|ts|mts|cts|sh|bash)\s*$", re.IGNORECASE)


def browser_script_match(text):
    """The label of the first browser-by-script pattern in text, or None."""
    for pattern, label in _BROWSER_PATTERNS:
        if pattern.search(text):
            return label
    return None


def write_browser_report(detail):
    """Append one BLOCKED line to the browser report — JOBAPPLY_BROWSER_REPORT, set
    by the wrapper to <data root>/output/browser_report_<ts>.md; routine stops the
    round on a BLOCKED line. Never writes keys/env values (secret-looking variables
    are redacted), and a failure to write must never change the verdict."""
    path = os.environ.get("JOBAPPLY_BROWSER_REPORT")
    if not path:
        return
    try:
        detail = _SECRET_VAR_RE.sub("<redacted>", (detail or ""))
        detail = detail.replace("\r", " ").replace("\n", " ")[:200]
        header = "# Browser tool report\n"
        needs_header = True
        try:
            with open(path, "r", encoding="utf-8") as fh:
                needs_header = not fh.read(len(header)).startswith("# Browser tool report")
        except OSError:
            pass  # missing or unreadable: (re)create with the header
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            if needs_header:
                fh.write(header)
            fh.write("- {} BLOCKED browser-by-script ({}): {}\n".format(
                time.strftime("%H:%M:%S"), tool, detail))
    except Exception:
        pass  # reporting is best-effort; the verdict stands either way


def deny_browser(detail, label):
    """The circuit breaker deny. The reason starts with "BROWSER-001:" — the pi
    adapter aborts the run on that prefix; on Claude the wrapper ends the round
    from the report line."""
    write_browser_report(detail)
    sys.stderr.write(_BROWSER_DENY + " [matched: {}]\n".format(label))
    sys.exit(2)


# --- BROWSER-002 (owner pick 2026-12-12, Proposal-1): clicks through the tool only ---
# p1: "clicks must go through the Playwright tool; if the AI has to switch to scripts,
# the round stops." TL-015/TL-016: when the tab is hidden, browser_click times out
# ("Timeout ... waiting for element to be visible, enabled and stable") and the worker
# fell back to page JavaScript through browser_evaluate (147 calls in one round). Two
# rails close that path:
#   1. browser_evaluate is READ-ONLY: any page action in the evaluated function denies
#      (click, dispatch, synthetic input events, submit/reset, focus, value/checked/
#      selected/innerHTML assignments, execCommand, setAttribute, DOM mutation).
#      Reads stay allowed: querySelector/getAttribute/innerText reads, JSON.stringify,
#      and scrolling (scrollIntoView/scrollTo/scrollBy) — scrolling changes the
#      viewport only, touches no DOM or form state, and is the sanctioned way to bring
#      an element into view for browser_click. browser_run_code_unsafe is blocked
#      outright (it can do everything evaluate can, plus full Playwright).
#   2. Two consecutive browser_click timeouts trip a mechanical stop: every further
#      browser_* call denies with the RED FLAG reason, and one BLOCKED line carrying
#      the literal lands in JOBAPPLY_BROWSER_REPORT so the wrapper ends the round.
# The counter state is one small JSON file PER ROUND, next to the browser report (the
# report name carries the round timestamp, run_scheduled.sh:67); without a report path
# it falls back to JOBAPPLY_GUARD_STATE, then <JOBAPPLY_DATA>/output with a TTL.
# Reading state fails open (a lost counter costs at most one extra timeout, never a
# wrongly stopped round); the trip itself is sticky for the rest of the round.

CLICK_TIMEOUT_RE = re.compile(
    r"[Tt]imeout|[Tt]imed out"
    r"|waiting for element to be visible, enabled and stable")
RED_FLAG_CLICK = "RED FLAG: BROWSER_CLICK"
CLICK_STATE_TTL = 12 * 3600  # seconds; only for the shared-name fallback path

# Page-action shapes inside a browser_evaluate function. Matched against a normalized
# copy of the function text: bracket access (el['click']()) is rewritten to dot form
# first, then single/double-quoted STRING CONTENTS are blanked so innocent text inside
# literals (docs, selectors like 'data-click-count') does not trip. Trade-off (safety
# first): backtick template literals are NOT blanked (they often embed code), and an
# action smuggled through a string only fires via eval/new Function, which the
# BROWSER-001 patterns and this list would have to name anyway — an accident guard
# against a deliberate evader is out of scope. Local-object writes (`out.value = x`)
# can trip the assignment rule; prefer object literals ({value: ...}) in read scripts.
_PAGE_ACTION_PATTERNS = [
    (r"\.\s*click\s*(?:\?\.\s*)?\(", "element.click()"),
    (r"\bdispatchEvent\s*\(", "dispatchEvent()"),
    (r"\bnew\s+(?:MouseEvent|PointerEvent|KeyboardEvent|InputEvent)\b",
     "synthetic MouseEvent/PointerEvent/KeyboardEvent/InputEvent"),
    (r"\.\s*submit\s*(?:\?\.\s*)?\(", "form.submit()"),
    (r"\brequestSubmit\s*\(", "form.requestSubmit()"),
    (r"\.\s*focus\s*(?:\?\.\s*)?\(", "element.focus() (focus only serves typing — type with browser_type)"),
    # assignments: .value/.checked/.selected/.selectedIndex/.innerText/.textContent/
    # .innerHTML/.outerHTML and their bracket forms (normalized to dot); compound
    # assignment (+=, -=) counts; == and === comparisons do not (negative lookahead).
    (r"\.\s*(?:selectedIndex|selected|checked|value|innerText|textContent"
     r"|innerHTML|outerHTML)\s*(?:\+|-|\*|/)?=(?!=)",
     "assignment to .value/.checked/.selected/.innerText/.textContent/.innerHTML"),
    (r"\bexecCommand\s*\(", "document.execCommand()"),
    (r"\.\s*reset\s*(?:\?\.\s*)?\(", "form.reset()"),
    (r"\b(?:appendChild|removeChild|insertBefore|replaceChild|insertAdjacentHTML)\s*\(",
     "DOM mutation"),
    (r"\bdocument\s*\.\s*(?:write|writeln)\s*\(", "document.write()"),
]
_PAGE_ACTION_PATTERNS = [(re.compile(p), label) for p, label in _PAGE_ACTION_PATTERNS]
_SETATTR_RE = re.compile(
    r"\.\s*setAttribute\s*\(\s*['\"]\s*(?:value|checked|selected|selectedIndex)\b")
_BRACKET_PROP_RE = re.compile(r"\[\s*['\"]([A-Za-z_$][\w$]*)['\"]\s*\]")
_SQ_STR_RE = re.compile(r"'(?:[^'\\\n]|\\.)*'")
_DQ_STR_RE = re.compile(r'"(?:[^"\\\n]|\\.)*"')


def evaluate_action_match(text):
    """Label of the first page action in a browser_evaluate function, or None.
    Reads stay allowed: querySelector/getAttribute/innerText reads, JSON.stringify of
    reads, scrollIntoView/scrollTo/scrollBy (viewport only — no DOM or form state)."""
    norm = _BRACKET_PROP_RE.sub(r".\1", text or "")
    if _SETATTR_RE.search(norm):
        return "setAttribute('value'/'checked'/...)"
    stripped = _DQ_STR_RE.sub('""', norm)
    stripped = _SQ_STR_RE.sub("''", stripped)
    for pattern, label in _PAGE_ACTION_PATTERNS:
        if pattern.search(stripped):
            return label
    return None


def _upload_dirs():
    """(uploads folder, cover letters folder) the worker may upload from — under the data
    root the wrapper exported (the engine dir only in the legacy layout, like every other
    per-user path of this guard)."""
    out = os.path.join(os.environ.get("JOBAPPLY_DATA") or _ENGINE_DIR, "output")
    return (os.path.abspath(os.path.join(out, "uploads")),
            os.path.abspath(os.path.join(out, "cover_letters")))


def upload_paths_outside(paths):
    """The upload paths NOT inside the allowed folders ([] = all fine or none given).
    Symlinks are resolved first, so a link inside an allowed folder that points out is
    caught; a relative path resolves against the session's working folder, the way the
    browser tool resolves it. The folder itself is not a file and does not count as inside."""
    if paths is None:
        return []
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list):
        return []
    roots = [os.path.realpath(d) for d in _upload_dirs()]
    bad = []
    for p in paths:
        if not isinstance(p, str) or not p:
            continue
        real = os.path.realpath(p)
        inside = False
        for r in roots:
            try:
                if real != r and os.path.commonpath([r, real]) == r:
                    inside = True
            except ValueError:
                pass
        if not inside:
            bad.append(p)
    return bad


def deny_upload():
    uploads, letters = _upload_dirs()
    sys.stderr.write(
        "GUARD BLOCKED: upload files only from {} (the CV) or {} — never from another "
        "folder.\n".format(uploads, letters))
    sys.exit(2)


def _click_state_path():
    """Per-round counter file: next to the browser report (whose name carries the
    round timestamp), else JOBAPPLY_GUARD_STATE, else <JOBAPPLY_DATA>/output."""
    p = os.environ.get("JOBAPPLY_GUARD_STATE")
    if p:
        return p
    rep = os.environ.get("JOBAPPLY_BROWSER_REPORT")
    if rep:
        d = os.path.dirname(rep)
        name = "guard_clickstate_" + os.path.basename(rep) + ".json"
        return os.path.join(d, name) if d else name
    data = os.environ.get("JOBAPPLY_DATA")
    if data:
        return os.path.join(data, "output", "guard_clickstate.json")
    return None


def _read_click_state():
    """(consecutive_timeouts, tripped). Fail open: unreadable/stale state counts as
    0/untripped — a lost counter costs at most one extra timeout, never a false stop."""
    path = _click_state_path()
    if not path:
        return 0, False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        if st.get("tripped"):
            return 2, True  # sticky for the round, whatever n says
        ts = float(st.get("ts") or 0)
        if time.time() - ts > CLICK_STATE_TTL:
            return 0, False
        return max(0, min(int(st.get("n") or 0), 1)), False
    except Exception:
        return 0, False


def _write_click_state(n, tripped):
    path = _click_state_path()
    if not path:
        return
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"n": int(n), "tripped": bool(tripped), "ts": time.time()}, fh)
    except Exception:
        pass  # counter bookkeeping must never crash the tool call


def click_result_timed_out(response):
    """True when a browser_click tool result carries the Playwright timeout signature
    (TL-016: `Timeout ... waiting for element to be visible, enabled and stable`).
    Any non-timeout outcome (success or another error) breaks the streak."""
    text = "\n".join(_input_strings(response or {}))
    return bool(CLICK_TIMEOUT_RE.search(text))


def write_click_red_flag():
    """One BLOCKED line carrying the literal RED FLAG: BROWSER_CLICK into
    JOBAPPLY_BROWSER_REPORT — the file routine's wrappers grep (browser_stop_reason,
    run_scheduled.sh:100-103 / apply_one.sh:83-86) to stop the round mechanically,
    even if the model ignores the deny message. Same best-effort contract as
    write_browser_report: a failed write never changes the verdict."""
    path = os.environ.get("JOBAPPLY_BROWSER_REPORT")
    if not path:
        return
    try:
        header = "# Browser tool report\n"
        needs_header = True
        try:
            with open(path, "r", encoding="utf-8") as fh:
                needs_header = not fh.read(len(header)).startswith("# Browser tool report")
        except OSError:
            pass
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            if needs_header:
                fh.write(header)
            fh.write("- {} BLOCKED {} — two consecutive browser_click timeouts; "
                     "every further browser_* call is denied\n".format(
                         time.strftime("%H:%M:%S"), RED_FLAG_CLICK))
    except Exception:
        pass


def deny_red_flag():
    """The mechanical click-stop: block the browser_* call AND report. A plain deny
    (no BROWSER-001 prefix — the pi adapter must not abort; the wrapper ends the
    round off the report line)."""
    write_click_red_flag()
    sys.stderr.write(
        "GUARD BLOCKED: {} — two clicks in a row timed out; stop the round and report "
        "it. Do not retry another way: append {} to the run log and end the run.\n"
        .format(RED_FLAG_CLICK, RED_FLAG_CLICK))
    sys.exit(2)


def deny_page_action(label):
    sys.stderr.write(
        "GUARD BLOCKED: Page scripts are for reading only. Click with browser_click, "
        "type with browser_type, pick options with browser_select_option. "
        "[page action in browser_evaluate: {}] If browser_click itself times out, do "
        "NOT fall back to scripts: bring the tab to front, take a fresh snapshot, "
        "retry once; two timeouts in a row = `{}`, end the run.\n"
        .format(label, RED_FLAG_CLICK))
    sys.exit(2)


# --- ACCOUNT-001 (owner pick 2026-12-13, LIVE-001): no account creation, no ---------
# third-party sign-in. TL-055: on app.alignerr.com the worker clicked "Continue with
# LinkedIn" to sign UP for an account (OAuth) — programs never create accounts; a
# job whose apply path needs one is skipped (skipped_account_required) and the round
# continues with the next job. The guard denies the CLICK by element name: a
# sign-up / register / "join now" button, or a "Continue/Sign in/Log in/Apply with
# <provider>" button (EN + DE + ES, case-insensitive). Matched against the PRIMARY
# name only — parenthetical destination notes in a description (the real TL-055
# name "Apply now (goes to app.alignerr.com signup)") are stripped first, so
# LinkedIn's own Easy Apply / Apply / Submit application / Next / Review stay
# allowed. No host allowlist on purpose: the worker is already logged in to LinkedIn
# and must never sign in anywhere, and a bare "Sign in" (no provider named) stays
# allowed for the same reason — blocking everywhere found no false positive in the
# TL-055 traces. Plain deny (no abort, no report line): the worker skips and moves on.

_ACCOUNT_PATTERNS = [
    # account creation — EN / DE / ES
    (re.compile(r"\bsign[\s-]*up\b", re.IGNORECASE), "sign up"),
    (re.compile(r"\bcreate\s+(?:an?\s+)?account\b", re.IGNORECASE), "create account"),
    (re.compile(r"\bregister\b", re.IGNORECASE), "register"),
    (re.compile(r"\bregistrieren\b", re.IGNORECASE), "registrieren"),
    (re.compile(r"\bkonto\s*erstellen\b", re.IGNORECASE), "konto erstellen"),
    (re.compile(r"\bcrear\s+(?:una\s+)?cuenta\b", re.IGNORECASE), "crear cuenta"),
    (re.compile(r"\breg[ií]strate\b", re.IGNORECASE), "regístrate"),
    (re.compile(r"\bregistrarse\b", re.IGNORECASE), "registrarse"),
    (re.compile(r"\bjoin\s+now\b", re.IGNORECASE), "join now"),
    # third-party sign-in — "<verb> with <provider>" (EN), DE, ES
    (re.compile(r"\b(?:continue|sign[\s-]*in|log[\s-]*in|apply)\s+with\s+"
                r"(?:google|linkedin|apple|microsoft|facebook|github)\b",
                re.IGNORECASE),
     "continue/sign in/log in/apply with Google/LinkedIn/Apple/Microsoft/Facebook/GitHub"),
    (re.compile(r"\bmit\s+(?:google|linkedin|apple)\s+(?:anmelden|fortfahren)\b",
                re.IGNORECASE), "mit Google/LinkedIn/Apple anmelden/fortfahren"),
    (re.compile(r"\b(?:continuar|continúá)\s+con\s+(?:google|linkedin)\b",
                re.IGNORECASE), "continuar con Google/LinkedIn"),
]

_ACCOUNT_DENY = (
    "GUARD BLOCKED: this site wants an account or a sign-in with another service "
    "— never create accounts. Skip this job: log skipped_account_required: <host> "
    "and continue with the next job."
)

_PARENS_RE = re.compile(r"\([^)]*\)")


def account_texts(tin):
    """The element names an account click can hide in: browser_click/type's
    `element` description and fill_form's per-field `name`s."""
    out = []
    el = tin.get("element")
    if isinstance(el, str) and el.strip():
        out.append(el)
    fields = tin.get("fields")
    if isinstance(fields, list):
        for f in fields:
            if isinstance(f, dict):
                name = f.get("name")
                if isinstance(name, str) and name.strip():
                    out.append(name)
    return out


def account_match(texts):
    """(label, name) of the first account-creation / third-party sign-in name, or
    None. Parentheticals are stripped before matching: they carry destination
    notes, not the button's own name."""
    for text in texts:
        core = _PARENS_RE.sub(" ", text)
        for pattern, label in _ACCOUNT_PATTERNS:
            if pattern.search(core):
                return label, text
    return None


def deny_account(name):
    sys.stderr.write(_ACCOUNT_DENY + " [element: \"{}\"]\n".format(
        (name or "").replace("\r", " ").replace("\n", " ")[:120]))
    sys.exit(2)


# --- LANG-001 (owner pick 2026-12-13, LIVE-001): the language stamp gates the apply -
# TL-055: the worker knew the language gate but judged the language itself; the
# checker (job_language.py) was never run. Shared contract (routine builds the
# engine side): the wrapper exports JOBAPPLY_POSTING_LANGUAGES (comma codes; empty
# or unset = gate OFF), and `job_language.py --job-id <id>` writes the per-job stamp
# at <JOBAPPLY_DATA>/output/lang_checks/<id>.json (fallback root: this engine dir).
# While the gate is ON, any tool call that writes an `APPLY START: job_id=<id>` line
# (a Bash command, or written/edited file content) or inserts into applications for
# <id> (sqlite MCP write_query, or the sqlite3 CLI) denies unless the stamp's
# verdict is `pass`, or `unclear` with `verdict_worker` = `pass`. Verdict `skip`
# (or verdict_worker skip) denies with the skip message; a missing or unusable
# stamp denies with the run-check message — re-running the checker is safe, so
# this side fails closed. job_id parsing is digits, quoted or bare.


_APPLY_START_RE = re.compile(
    r"APPLY\s*START\s*:\s*job_id\s*=\s*[\"']?(\d+)", re.IGNORECASE)

_INSERT_APPS_RE = re.compile(
    r"INSERT\s+INTO\s+applications\b\s*(?:\(([^)]*)\))?", re.IGNORECASE)


def _split_values_row(row):
    """Split one VALUES row on its top-level commas; quoted strings (doubled or
    backslash-escaped quotes inside) and nested parens never split. Stops at the
    row's closing paren."""
    parts, buf, depth, quote = [], [], 0, None
    i = 0
    while i < len(row):
        ch = row[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(row):
                buf.append(row[i:i + 2])
                i += 2
                continue
            if ch == quote:
                quote = None
            buf.append(ch)
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _sql_insert_job_ids(sql):
    """The digit job_id values of INSERT INTO applications statements in sql —
    quoted ('450…') or bare. Column-list/VALUES position mapping when a column
    list is given (the worker's real shape, TL-055); without one the first VALUES
    value is job_id (schema.sql puts it first). Only the first VALUES tuple per
    statement is parsed — this pipeline inserts one row per apply."""
    ids = []
    for m in _INSERT_APPS_RE.finditer(sql):
        cols = None
        if m.group(1) is not None:
            cols = [c.strip().strip("`\"[]'").lower() for c in m.group(1).split(",")]
        tail = sql[m.end():]
        vm = re.search(r"\bVALUES\b", tail, re.IGNORECASE)
        if not vm:
            continue
        vtail = tail[vm.end():]
        start = vtail.find("(")
        if start < 0:
            continue
        row = _split_values_row(vtail[start + 1:])
        idx = cols.index("job_id") if cols and "job_id" in cols else 0
        if idx < len(row):
            val = row[idx].strip().strip("'\"").strip()
            if re.fullmatch(r"\d+", val) and val not in ids:
                ids.append(val)
    return ids


def lang_gate_denials(text):
    """The LANG-001 deny reasons text triggers — one per job_id named by an
    APPLY START line or an applications INSERT without an allowing stamp — in
    order. Gate off (empty list) while JOBAPPLY_POSTING_LANGUAGES is unset or
    empty. The per-id verdict lives in db_rules.lang_stamp_denial (single
    implementation — record.py asks the same question about its own row)."""
    allowed = os.environ.get("JOBAPPLY_POSTING_LANGUAGES", "")
    if not allowed:
        return []
    reasons = []
    seen = set()

    def check(job_id):
        if job_id in seen:
            return
        seen.add(job_id)
        message = db_rules.lang_stamp_denial(
            job_id,
            data_root=os.environ.get("JOBAPPLY_DATA") or _ENGINE_DIR,
            allowed_languages=allowed)
        if message:
            reasons.append(message)

    for m in _APPLY_START_RE.finditer(text):
        check(m.group(1))
    for job_id in _sql_insert_job_ids(text):
        check(job_id)
    return reasons


def deny_lang(reason):
    sys.stderr.write(reason + "\n")
    sys.exit(2)


# --- PORT-001 B2 (owner approved 2026-12-13, audit row 29, ref commit 4b0e1f9): the ----
# suppression rules of CLAUDE.template.md steps 2/4.2 enforced IN CODE at INSERT time.
# Until now they lived only in the worker's prose (the mandatory per-card queries of
# step 4.2) — one bad turn could double-apply; the original measured 18 same-title
# pairs inside the window and two genuine double submissions before it added this
# backstop. On ANY tool call whose payload carries a plain
# `INSERT INTO applications (cols) VALUES (literals)` — the sqlite MCP write_query AND
# the sqlite3 CLI line, the same two paths LANG-001 already parses — the guard opens
# the DB the INSERT targets READ-ONLY (file:...?mode=ro URI; the guard NEVER writes to
# the DB) and denies the row that would break a rule, in the template's own step-4.2
# order:
#   1 DUPLICATE        job_id already has a row (any status: applied / prepared, and a
#                      B1 pending row counts as present) → dedup_violation
#   2 REAPPLY          the company interviewed us and then rejected us within
#                      REAPPLY_INTERVIEW_REJECT_COOLDOWN_DAYS (run_config.txt)
#                      → skipped_reapply_cooldown
#   3 ACTIVE PIPELINE  the company has an open outcome (invited / assessment /
#                      interviewing / offer) → skipped_active_pipeline
#   4 BLOCKLIST        the company is on profile.yaml job_search.company_blocklist and
#                      its entry is not yet past its `until` date (a past date lifts
#                      itself; no until = indefinite) → skipped_blocklist
#   5 GHOST            >= GHOST_MIN_APPLIES rows, ALL still outcome='no_response',
#                      oldest >= GHOST_SEASONING_DAYS (run_config.txt) → skipped_ghost
#   6 REAPPLY (repost) same company + same normalised title (gender tags like (m/w/d),
#                      "all genders", punctuation, capitalisation, word order and
#                      remote/hybrid/onsite tokens ignored) within
#                      DUPLICATE_POSTING_WINDOW_DAYS (run_config.txt)
#                      → skipped_duplicate_posting
# Differences from the original's four rules (this repo's template is the program of
# record): this template has NO company-apply cap (the original's fourth rule —
# nothing to enforce); the reapply cooldown here is interview-then-rejected (90 d,
# event-based), and the ghost and active-pipeline holds ARE enforced here — on a
# FRESH read at write time, which answers the original's staleness worry: a fresh
# read denies only what the rule states right now, and the deny costs one skipped
# application, never data. Companies are matched case- and whitespace-insensitively
# EXACTLY (brand variants stay the worker's prompt-side judgement — a fuzzy company
# match here would deny real applications). Every check FAILS OPEN: an unparsable
# payload, a missing (first-run) or locked DB, an unreadable profile.yaml /
# run_config.txt, or a missing/unparsable knob turns THAT rule off for this call —
# never a deny on guessed defaults (the check is a backstop over the worker's own
# mandatory step-2/4.2 queries; a wrong deny silently blocks a real application).

# The rule ENGINE below the parsers — the suppression rules themselves, the
# blocklist reader, the run_config knob reader and the READ-ONLY DB connection —
# lives in db_rules.py (DBTOOL-001: one implementation for the guard AND
# record.py). This file keeps only what is guard-shaped: the SQL/text parsing of
# tool payloads and the path resolution.

def _suppression_paths():
    """(applications.db, profile.yaml, run_config.txt) the way the guard already
    resolves per-user paths (the LANG-001 stamp root): the data root when the wrapper
    exported JOBAPPLY_DATA (bind_user.sh binds applications.db and profile.yaml
    there; worker_lib.sh reads run_config.txt from there), else the engine dir —
    so the DB the guard reads is exactly the file the sqlite MCP server writes."""
    root = os.environ.get("JOBAPPLY_DATA") or _ENGINE_DIR
    return (os.path.join(root, "applications.db"),
            os.path.join(root, "profile.yaml"),
            os.path.join(root, "run_config.txt"))



def _split_sql_tuple(text):
    """Split the INSIDE text of a SQL (...) on its top-level commas; single-quoted
    literals (with the '' escape) and nested parens never split. Returns (parts, i)
    where i is the index of the closing paren — or None when the text ends mid-literal
    or with unbalanced parens (the fail-open signal)."""
    parts, buf, depth, quote = [], [], 0, None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "'" and text[i + 1:i + 2] == "'":
                buf.append("'")
                i += 2
                continue
            if ch == "'":
                quote = None
        elif ch == "'":
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            if depth == 0:
                parts.append("".join(buf))
                return parts, i
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    return None  # ended mid-literal / unbalanced


_PARSE_FAILED = object()  # sentinel: this one token is not a plain SQL literal


def _parse_sql_literal(token):
    """One VALUES token: a single-quoted string ('' unescaped), bare NULL, or a plain
    number. Anything else (expression, function call, bind parameter, malformed
    literal) refuses — the documented INSERT shape never carries one."""
    t = token.strip()
    if not t:
        return _PARSE_FAILED
    if t.upper() == "NULL":
        return None
    if len(t) >= 2 and t[0] == "'" and t[-1] == "'":
        inner = t[1:-1]
        if "\x00" in inner:
            return _PARSE_FAILED
        sentinel_free = inner.replace("''", "\x00")
        if "'" in sentinel_free:
            return _PARSE_FAILED  # an unescaped quote inside — malformed literal
        return sentinel_free.replace("\x00", "'")
    if re.fullmatch(r"-?\d+(\.\d+)?", t):
        return t
    return _PARSE_FAILED


def parse_applications_insert_fields(sql):
    """[{column: value}] for every plain `INSERT INTO applications (cols) VALUES
    (literals)` in sql — [] when there is none, None when an applications INSERT is
    present but cannot be confidently read (the fail-open signal: a column-less
    INSERT cannot be mapped without guessing, a value is not a plain literal, a
    tuple is unbalanced). Only a column-list shape is read (the documented shape,
    CLAUDE.template.md step 8) and only its first VALUES tuple — this pipeline
    inserts one row per apply."""
    out = []
    for m in _INSERT_APPS_RE.finditer(sql):
        if m.group(1) is None:
            return None  # column-less INSERT: refuse to guess the positions
        cols = []
        for tok in m.group(1).split(","):
            col = tok.strip().strip("`\"[]").lower()
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", col):
                return None
            cols.append(col)
        tail = sql[m.end():]
        vm = re.search(r"\bVALUES\b", tail, re.IGNORECASE)
        if not vm:
            return None
        vtail = tail[vm.end():]
        start = vtail.find("(")
        if start < 0:
            return None
        parsed = _split_sql_tuple(vtail[start + 1:])
        if not parsed:
            return None
        row = parsed[0]
        if len(row) != len(cols):
            return None
        fields = {}
        for col, tok in zip(cols, row):
            value = _parse_sql_literal(tok)
            if value is _PARSE_FAILED:
                return None
            fields[col] = value
        out.append(fields)
    return out


def suppression_denials(sql):
    """[message] when an applications INSERT in sql would break the first suppression
    rule (template step-4.2 order), [] to allow. FAILS OPEN everywhere: an unparsable
    payload, no applications INSERT, a missing (first-run) or locked DB, an unreadable
    profile.yaml or run_config.txt — no enforcement, never a guessed deny. Every
    failure mode lands here, so one weird tool payload can never crash a tool call."""
    try:
        inserts = parse_applications_insert_fields(sql)
        if not inserts:  # None (unreadable) or [] (none present): allow
            return []
        if not any(f.get("job_id") or f.get("company") for f in inserts):
            return []
        db_path, profile_path, config_path = _suppression_paths()
        conn = db_rules.connect_applications_ro(db_path)
        if conn is None:
            return []
        try:
            for fields in inserts:
                message = db_rules.row_denials(conn, fields, profile_path, config_path)
                if message:
                    return [message]
            return []
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        return []


def deny_suppression(message):
    """A suppression deny is a plain skip-and-continue (no abort, no ISSUE line): the
    message names the run-log marker the template already uses and the worker moves
    to the next job."""
    sys.stderr.write(message + "\n")
    sys.exit(2)


# --- PORT-001 B1 (owner approved 2026-12-13): the ONE finalise UPDATE ---------------
# The two-phase live write of CLAUDE.template.md steps 4.7/4.8: a status='pending'
# row goes in right before the final Submit click, and right after the submit is
# confirmed the worker finalises it with EXACTLY ONE UPDATE shape ("one statement
# per call, no other SQL in the same call"):
#
#   UPDATE applications SET status='applied', applied_at='<ts>', status_updated_at='<ts>',
#          outcome='no_response', outcome_at='<ts>', notes='<text>'
#          WHERE job_id='<id>' AND status='pending';
#
# The shape is anchored and quote-aware (a ';' or a mutation keyword inside the
# notes literal must not break it; a second statement after it must still deny):
#   - table exactly applications; ALL SIX columns assigned, any order, each exactly
#     once (the template's shape lists six — a subset would allow status-only
#     rewrites or a hand-advanced outcome; deliberate deviation from the original,
#     which allowed any non-empty subset of them)
#   - every value a single-quoted SQL literal ('' escape) — no NULL, no numbers, no
#     functions: the template stamps literal UTC 'YYYY-MM-DD HH:MM:SS' strings here
#     (datetime('now') appears only in its SELECTs), so a function call denies
#   - status pinned to 'applied', outcome pinned to 'no_response' (the F-4 baseline
#     is set here, never hand-advanced)
#   - WHERE exactly job_id='<literal>' AND status='pending' in either order — a
#     WHERE on company (or anything else) denies
#   - exactly one statement: on the MCP path the whole query is the statement; on
#     the CLI path the rest of the command outside the statement (quote chars
#     blanked) may carry shell plumbing but no SQL statement of any kind — not
#     even a plain SELECT
# Everything else denies with the message each path used before B1. This is a
# shape check only — the guard reads no DB row for it (a finalise whose WHERE
# matches nothing is a no-op, and stays allowed: the worker cannot tell a pending
# row from a settled one without writing).

_FINALISE_TABLE_RE = re.compile(r"\bUPDATE\s+applications\s+SET\b", re.IGNORECASE)
# The CLI remainder (the command with the statement blanked, quote chars
# blanked) must match NOTHING here: any further SQL statement — a mutation or a
# plain SELECT — means a second statement in the same call, which the template
# forbids ("one statement per call, no other SQL in the same call").
_FINALISE_REST_SQL_RE = re.compile(
    r"\b(SELECT|INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP|VACUUM|ATTACH"
    r"|DETACH|REINDEX|PRAGMA|BEGIN|COMMIT|ROLLBACK|ANALYZE|EXPLAIN|WITH|VALUES)\b",
    re.IGNORECASE)
_FINALISE_COLUMNS = ("status", "applied_at", "status_updated_at", "outcome",
                     "outcome_at", "notes")
_FINALISE_WHERE_COLUMNS = ("job_id", "status")
_FINALISE_PINNED = {"status": "applied", "outcome": "no_response"}


def _sq_spans(text):
    """Spans (start, end past the close) of the single-quoted SQL literals in text
    ('' is the escape and stays inside; an unterminated literal runs to end of text).
    Double quotes are NOT tracked: on the CLI path the whole statement sits inside a
    bash double-quoted argument, and only the SQL single quotes matter here."""
    spans, i, n = [], 0, len(text)
    while i < n:
        if text[i] == "'":
            j = i + 1
            while j < n:
                if text[j] == "'":
                    if text[j + 1:j + 2] == "'":
                        j += 2
                        continue
                    break
                j += 1
            spans.append((i, min(j + 1, n)))
            i = min(j + 1, n)
        else:
            i += 1
    return spans


def _read_sq_literal(text, i):
    """A single-quoted SQL literal whose opening quote is at text[i]: its value
    ('' unescaped) and the index past the closing quote — or None when text[i]
    is no quote or the literal never terminates (the shape refuses, never guesses)."""
    if i >= len(text) or text[i] != "'":
        return None
    buf, j, n = [], i + 1, len(text)
    while j < n:
        ch = text[j]
        if ch == "'":
            if text[j + 1:j + 2] == "'":
                buf.append("'")
                j += 2
                continue
            return "".join(buf), j + 1
        buf.append(ch)
        j += 1
    return None  # unterminated literal


def parse_finalise_update(text, start):
    """Parse the ONE allowed finalise UPDATE starting at `start` (a
    _FINALISE_TABLE_RE match position). Returns ({column: value}, end) with end
    just past the statement's terminating ';' (or past its last character when
    the text ends the statement) — or None when anything differs from the shape
    (wrong column, a value that is no plain literal, a missing WHERE pin, extra
    tokens: every deviation refuses)."""
    m = _FINALISE_TABLE_RE.match(text, start)
    if not m:
        return None
    i, n = m.end(), len(text)
    fields = {}

    def skip_ws(i):
        while i < n and text[i].isspace():
            i += 1
        return i

    def read_column(i):
        m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[i:])
        if not m:
            return None, i
        return m.group(0).lower(), i + m.end()

    # SET: `<column> = '<literal>'` pairs separated by top-level commas (commas
    # inside a literal are consumed by the literal reader, so they never split).
    while True:
        i = skip_ws(i)
        col, i = read_column(i)
        if col is None or col not in _FINALISE_COLUMNS or col in fields:
            return None
        i = skip_ws(i)
        if text[i:i + 1] != "=" or text[i + 1:i + 2] == "=":
            return None
        i = skip_ws(i + 1)
        lit = _read_sq_literal(text, i)
        if lit is None:
            return None
        fields[col], i = lit
        i = skip_ws(i)
        if text[i:i + 1] == ",":
            i += 1
            continue
        wm = re.match(r"WHERE\b", text[i:], re.IGNORECASE)
        if not wm:
            return None
        i += wm.end()
        break

    if set(fields) != set(_FINALISE_COLUMNS):
        return None  # all six, no subset, no extra
    for col, pinned in _FINALISE_PINNED.items():
        if fields[col] != pinned:
            return None

    # WHERE: exactly `job_id='<literal>' AND status='pending'` in either order.
    seen = {}
    for round_no in (1, 2):
        i = skip_ws(i)
        col, i = read_column(i)
        if col is None or col not in _FINALISE_WHERE_COLUMNS or col in seen:
            return None
        i = skip_ws(i)
        if text[i:i + 1] != "=" or text[i + 1:i + 2] == "=":
            return None
        i = skip_ws(i + 1)
        lit = _read_sq_literal(text, i)
        if lit is None or not lit[0]:
            return None
        seen[col], i = lit
        if round_no == 1:
            i = skip_ws(i)
            am = re.match(r"AND\b", text[i:], re.IGNORECASE)
            if not am:
                return None
            i += am.end()
    if seen.get("status") != "pending":
        return None

    i = skip_ws(i)
    if i < n and text[i] == ";":
        i += 1
    elif i < n and not text[i].isspace():
        return None  # anything but the terminator (or end of text) denies
    return fields, i


def _finalise_occurrences(text):
    """The _FINALISE_TABLE_RE matches OUTSIDE single-quoted literals — a notes
    value that merely contains the phrase must not count as a statement."""
    spans = _sq_spans(text)
    return [m for m in _FINALISE_TABLE_RE.finditer(text)
            if not any(s <= m.start() < e for s, e in spans)]


def query_allowed_finalise_update(query):
    """MCP write_query: True only when the whole query is EXACTLY the finalise
    UPDATE — one statement, nothing before it, nothing after it."""
    text = query.strip()
    occ = _finalise_occurrences(text)
    if len(occ) != 1 or text[:occ[0].start()].strip():
        return False
    parsed = parse_finalise_update(text, occ[0].start())
    if parsed is None:
        return False
    _fields, end = parsed
    return not text[end:].strip()


def bash_finalise_update_allowed(cmd):
    """CLI verdict for a Bash command naming applications.db: None when the command
    carries no applications UPDATE outside its literals (caller falls back to the
    keyword scan it always ran), True when EXACTLY ONE finalise-shaped statement
    spans the command's SQL (the rest of the command — its shell plumbing — may
    carry no other mutation keyword and no applications INSERT; deliberately raw:
    outside the statement no SQL literal is legitimate, so nothing can hide),
    False otherwise (deny, with the message the CLI path always gave)."""
    occ = _finalise_occurrences(cmd)
    if not occ:
        return None
    if len(occ) != 1:
        return False
    parsed = parse_finalise_update(cmd, occ[0].start())
    if parsed is None:
        return False
    _fields, end = parsed
    rest = cmd[:occ[0].start()] + " " * (end - occ[0].start()) + cmd[end:]
    # Deliberately raw: outside the statement no SQL literal is legitimate, so
    # both the quote characters and the keywords must be gone — whatever shell
    # plumbing remains carries no SQL statement of any kind.
    rest = rest.replace('"', " ").replace("'", " ")
    if _FINALISE_REST_SQL_RE.search(rest):
        return False
    return True


# --- PORT-001 B2 / LIVE-002 item 2 (owner approved 2026-12-13): the bypass closure ---
# TL-059: the worker wrote its applications row with a `python3` heredoc
# (sqlite3.connect) — a path the guard never inspects, so the LANG-001 stamp gate and
# the suppression checks above were both bypassable. Rule: the applications DB is
# reached ONLY through the sqlite tool (mcp__sqlite__*) or the sqlite3 CLI. Any
# command that names the DB file (applications.db — its basename, whatever path it is
# reached under) AND runs a program that executes code (python, node, ruby, perl,
# deno, bun, …) denies — READS too: the simple, safe line to draw (reads go through
# `sqlite3` / `sqlite3 -readonly` or the MCP server; a passive file reader like
# cat/grep stays allowed — it cannot commit). Same for a written script file whose
# CONTENT touches the DB (names applications.db, imports/uses the sqlite3 module) —
# the write is denied, so the later `python3 /tmp/x.py` runs against a file that was
# never created. Script-file content carrying a plain applications INSERT also gets
# the suppression checks (closes the `sqlite3 .read <file>` / script-file routes).
# Limits (accident guard, never a sandbox): a hand-typed command that hides the DB
# name behind an indirection (connect(DB_PATH), 'applications'+'.db') or an
# interpreter not in the list below is deliberate evasion — out of scope; a script
# file created OUTSIDE the guarded session is invisible to this hook.

_DB_BYPASS_PROG_RE = re.compile(
    r"\b(?:i?python[\d.]*|node(?:js)?|deno|bun|ruby[\d.]*|perl|php\d*|lua\d*"
    r"|java|Rscript|osascript)\b")
_DB_NAME_RE = re.compile(r"applications\.db")
_DB_MODULE_RE = re.compile(
    r"\bimport\s+sqlite3\b|\bsqlite3\s*\.\s*(?:connect|Connection)\b")
_SQL_FILE = re.compile(r"\.sql\s*$", re.IGNORECASE)

_DB_BYPASS_DENY = (
    "GUARD BLOCKED: write the applications table only with the sqlite tool "
    "(or the sqlite3 command) — never from python or another program. Reads and "
    "writes both go through mcp__sqlite__* or the sqlite3 CLI only.")


def deny_db_bypass():
    sys.stderr.write(_DB_BYPASS_DENY + "\n")
    sys.exit(2)


# --- DBTOOL-001 (owner pick 2026-12-13, Proposal-1): the worker records only ------
# through record.py. TL-059 wrote an applications row straight from python; B2
# closed the bypass; DBTOOL-001 goes one step further: in an armed APPLY-role
# worker session the guard denies EVERY direct write to the applications table —
# a sqlite MCP INSERT, the B1 finalise UPDATE, a sqlite3 CLI INSERT/UPDATE, and
# an applications INSERT carried in written script content (tomorrow's `.read`
# payload) — and points the worker at record.py, which runs the very same rules
# itself (db_rules.check_new_row) and resolves the DB from JOBAPPLY_DATA. The
# guard keeps its INSERT checks as the second line of defence on every path
# still allowed. The role marker is opt-in and narrow: only the exact value
# JOBAPPLY_ROLE=apply arms it (run_scheduled.sh / apply_one.sh export it —
# routine's half); the mail agent and every UNSET role keep today's behaviour,
# so an unset role can never widen the rails by accident. application_events
# writes and all reads stay exactly as before.

_RECORD_ONLY_DENY = (
    "GUARD BLOCKED: record applications only with record.py: python3 record.py "
    "pending|applied|prepared ... (see the program's step 4.7).")

_RECORD_SCRIPT_TOKENS = ("record.py", os.path.join(_ENGINE_DIR, "record.py"))
_PY3_INVOCATION_RE = re.compile(r"(?:^|[;&|(\s])python3\s+([^\s;&|]+)")
_APPS_INSERT_RE = re.compile(
    r"\bINSERT\s+(?:OR\s+REPLACE\s+|OR\s+IGNORE\s+)?INTO\s+applications\b",
    re.IGNORECASE)


def _role_apply():
    """True only in an armed worker session the wrapper marked as the job-apply
    worker (JOBAPPLY_ROLE=apply — run_scheduled.sh / apply_one.sh). The mail agent
    (JOBAPPLY_ROLE=mail) and every unset/other value keep today's behaviour."""
    return os.environ.get("JOBAPPLY_ROLE") == "apply"


def record_py_invocations_ok(cmd):
    """The ONE allowance carved out of the B2 bypass rule: True when EVERY python3
    program in cmd runs exactly the engine's record.py — `python3 record.py ...`
    (invoked from the engine dir) or `python3 <engine dir>/record.py ...`. Narrow
    on purpose: the token right after `python3` must be exactly that script path,
    so -c, -m, flags, a stdin '-', a heredoc ('<<'), a '<' redirection and any
    other script keep today's bypass deny; a python-family program that is not
    the literal token python3 (python, python3.11) never matches and denies as
    before. record.py needs no DB name on its command line (it resolves the DB
    from JOBAPPLY_DATA), so a compliant invocation usually never reaches the
    bypass check at all — the allowance makes that explicit and keeps compound
    commands like `python3 <engine>/record.py ... && sqlite3 applications.db
    "SELECT ..."` working (the sqlite3 part stays fully checked)."""
    seen = False
    for m in _PY3_INVOCATION_RE.finditer(cmd):
        seen = True
        if m.group(1) not in _RECORD_SCRIPT_TOKENS:
            return False
    return seen


def bypass_deny_needed(cmd):
    """True when the bypass rule must deny cmd: it runs a code-executing program
    that is NOT a compliant python3 record.py invocation. The allowance excuses
    exactly the python3-record.py pairs — every OTHER program the bypass rule
    names (node, ruby, perl, python, python3.11, …) denies as before, even next
    to a compliant record.py invocation in the same command."""
    others = [m.group(0) for m in _DB_BYPASS_PROG_RE.finditer(cmd)
              if m.group(0) != "python3"]
    if others:
        return True
    return not record_py_invocations_ok(cmd)


def deny_record():
    """The DBTOOL-001 deny: a plain skip-style exit 2 pointing the worker at
    record.py (the message is the contract's verbatim — one wording on every
    path that can write applications)."""
    sys.stderr.write(_RECORD_ONLY_DENY + "\n")
    sys.exit(2)


def role_writes_applications(text):
    """True when text (a Bash command, an MCP query, written script content)
    carries a DIRECT write to the applications table: an INSERT (any variant) or
    an UPDATE ... SET outside single-quoted literals. Reads and
    application_events writes never match."""
    return bool(_APPS_INSERT_RE.search(text)) or bool(_finalise_occurrences(text))


def _input_strings(value):
    """Every string in a tool input (recursing into MultiEdit's `edits` list)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out = []
        for v in value.values():
            out.extend(_input_strings(v))
        return out
    if isinstance(value, list):
        out = []
        for v in value:
            out.extend(_input_strings(v))
        return out
    return []


# ANY-USER-001 C4: prepared_actions.py is the app's writer, and JOBAPPLY_APPROVED_JOB is
# the wrapper's word that the USER approved one job — the worker touches neither.
_APPROVAL_RE = re.compile(r"prepared_actions|JOBAPPLY_APPROVED|\.apply\.lock")


def deny_approval(text):
    if _APPROVAL_RE.search(text):
        deny("only the user finishes or approves prepared applications "
             "(prepared_actions.py / JOBAPPLY_APPROVED_* / the run's lock are off-limits)")


if hook.get("hook_event_name") == "PostToolUse":
    # BROWSER-002: observe browser_click results for the two-timeout counter. Claude
    # wires this via the PostToolUse hook (.claude/settings.json); the pi adapter feeds
    # the same shape from its tool_result event. Observe-only: a non-timeout outcome
    # resets the streak, the second timeout in a row trips the mechanical stop
    # (deny-style exit 2 so the model sees the RED FLAG at once); nothing else runs here.
    if tool == "mcp__playwright__browser_click":
        n, tripped = _read_click_state()
        if not tripped:
            if click_result_timed_out(hook.get("tool_response")):
                n += 1
                if n >= 2:
                    _write_click_state(2, True)
                    deny_red_flag()  # writes the report line, exits 2
                _write_click_state(n, False)
            else:
                _write_click_state(0, False)  # success (or another error) breaks the streak
    sys.exit(0)

if tool.startswith("mcp__playwright__"):
    # BROWSER-002: once tripped, EVERY browser_* call denies (reads included — the
    # round is over; the wrapper stops it off the report line).
    _n, _tripped = _read_click_state()
    if _tripped:
        deny_red_flag()
    if tool in ("mcp__playwright__browser_click", "mcp__playwright__browser_type",
                "mcp__playwright__browser_fill_form"):
        # ACCOUNT-001: the element names are checked the same way on all three
        # (click's element, type's element, fill_form's per-field names).
        hit = account_match(account_texts(tin))
        if hit:
            deny_account(hit[1])
    if tool == "mcp__playwright__browser_file_upload" and _role_apply():
        # CVUPLOAD-001: `paths` (array of absolute file paths; omitted = cancel the file
        # chooser) may only name files inside output/uploads or output/cover_letters.
        bad = upload_paths_outside(tin.get("paths"))
        if bad:
            deny_upload()
    if tool == "mcp__playwright__browser_run_code_unsafe":
        # Blocked outright: it can do everything browser_evaluate can, plus full
        # Playwright — there is no read-only slice worth carving out.
        sys.stderr.write(
            "GUARD BLOCKED: browser_run_code_unsafe is not allowed. Read pages with "
            "browser_evaluate (read-only), act with browser_click / browser_type / "
            "browser_select_option.\n")
        sys.exit(2)
    if tool == "mcp__playwright__browser_evaluate":
        label = evaluate_action_match("\n".join(_input_strings(tin)))
        if label:
            deny_page_action(label)
    sys.exit(0)

if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
    fp = tin.get("file_path") or tin.get("notebook_path") or ""
    # BROWSER-001 also reads the CONTENT of script files (e.g. a /tmp scraper built
    # around connect_over_cdp); reports and logs (.md etc.) stay exempt. The pi
    # adapter keeps its original `path` key alongside `file_path` — drop both.
    content = "\n".join(_input_strings(
        {k: v for k, v in tin.items()
         if k not in ("file_path", "notebook_path", "path")}))
    if _SCRIPT_FILE.search(fp) or _SQL_FILE.search(fp) or content.startswith("#!") or tool == "NotebookEdit":
        label = browser_script_match(content)
        if label:
            deny_browser(fp, label)
        deny_approval(content)
        # PORT-001 B2 / LIVE-002 item 2: a script file that touches the DB is
        # denied at WRITE time — the later `python3 /tmp/x.py` then has no file;
        # a plain applications INSERT inside the file gets the same suppression
        # checks as the MCP/CLI paths (closes the `.read <file>` route).
        if _DB_NAME_RE.search(content) or _DB_MODULE_RE.search(content):
            deny_db_bypass()
        # DBTOOL-001: a written script is tomorrow's CLI payload — in an armed
        # apply-role session it may not carry a direct applications write (INSERT
        # any variant, or an applications UPDATE SET): deny at WRITE time with the
        # record.py pointer. Reports and logs (.md etc.) never reach this block.
        if _role_apply() and role_writes_applications(content):
            deny_record()
        for reason in suppression_denials(content):
            deny_suppression(reason)
    if path_protected(fp):
        deny("editing protected config/code file '{}'".format(fp))
    for reason in lang_gate_denials(content):
        deny_lang(reason)
    sys.exit(0)

# ANY-USER-001 C3: the one command whose body is data, not shell. Anchored on both
# ends; the delimiter is quoted (no expansion) and may not appear as a body line, so
# nothing can run after the heredoc closes.
_CARDS_DONE_RE = re.compile(
    r"python3 (?:" + re.escape(_ENGINE_DIR) + r"/)?cards\.py done "
    r"--query \d+ --page \d+ <<'([A-Z]+)'\n((?:[^\n\r\x00]*\n)*?)\1\n?")


def is_cards_done(cmd):
    m = _CARDS_DONE_RE.match(cmd)
    # match + end check, not fullmatch: the body must stop at the FIRST delimiter line.
    return bool(m) and m.end() == len(cmd)


if tool == "Bash":
    cmd = tin.get("command") or ""
    if is_cards_done(cmd):
        sys.exit(0)
    if reveals_secrets(cmd):
        deny("Keys stay in the environment — this command is not allowed")
    deny_approval(cmd)
    label = browser_script_match(cmd)
    if label:
        deny_browser(cmd, label)
    if re.search(r"applications\.db", cmd):
        # PORT-001 B2 / LIVE-002 item 2: only the sqlite tool / the sqlite3 CLI may
        # touch the DB — no code-executing program (python/node/ruby/…), reads
        # included; then the shape-level rules below. ONE narrow allowance
        # (DBTOOL-001): record.py — every python3 in the command must run exactly
        # the engine's record.py (no -c, no -m, no stdin/heredoc, no other script)
        # and NO other code-executing program may appear in the command; anything
        # else keeps today's bypass deny.
        if _DB_BYPASS_PROG_RE.search(cmd) and bypass_deny_needed(cmd):
            deny_db_bypass()
        if re.search(r">>?\s*\S*applications\.db", cmd) or re.search(
                r"\btee\b\s+\S*applications\.db", cmd):
            deny_db_bypass()  # a redirected/truncated DB file is not a sqlite write
        # DBTOOL-001: in an armed apply-role session the applications table is
        # written ONLY through record.py — a direct CLI INSERT (any variant) or
        # UPDATE (the B1 finalise included) denies here, before the B1 allowance
        # below can wave it through. application_events writes and reads pass.
        if _role_apply() and role_writes_applications(cmd):
            deny_record()
        # PORT-001 B1: the ONE finalise UPDATE (quote-aware carve-out — the notes
        # literal may itself carry ';' or a mutation keyword) is the only UPDATE
        # allowed; every other UPDATE/keyword denies with the message this path
        # always gave.
        _finalise = bash_finalise_update_allowed(cmd)
        if _finalise is False:
            deny("DB mutation beyond plain INSERT/SELECT on applications.db "
                 "(ALTER/CREATE/DROP/UPDATE/DELETE/REPLACE are off-limits)")
        if _finalise is None and re.search(r"\b(ALTER|CREATE|DROP|REINDEX|ATTACH|UPDATE|DELETE|REPLACE|VACUUM)\b", cmd, re.IGNORECASE):
            deny("DB mutation beyond plain INSERT/SELECT on applications.db "
                 "(ALTER/CREATE/DROP/UPDATE/DELETE/REPLACE are off-limits)")
        if re.search(r"\b(rm|mv|cp|shred|truncate)\b[^|;&]*applications\.db", cmd):
            deny("removing/moving/copying applications.db")
        # PORT-001 B2: an applications INSERT carried in the CLI line is checked
        # against the same suppression rules as the MCP path (same parser; fail open
        # on anything it cannot confidently read).
        if re.search(r"\bINSERT\s+INTO\s+applications\b", cmd, re.IGNORECASE):
            for reason in suppression_denials(cmd):
                deny_suppression(reason)
    if re.search(r"\b(rm|mv)\b[^|;&]*\bbackups/", cmd):
        deny("touching the DB backups directory")
    # writes into protected files: redirection target or mutating command + protected name
    m = re.search(r">>?\s*(\S+)", cmd)
    if m and path_protected(m.group(1)):
        deny("redirecting output into protected file '{}'".format(m.group(1)))
    if re.search(r"\b(sed\s+(-[a-zA-Z]*\s+)*-i|tee|chmod|chflags|ln)\b", cmd):
        for tok in re.findall(r"\S+", cmd):
            if path_protected(tok):
                deny("mutating protected file '{}'".format(tok))
    if re.search(r"\b(cp|mv)\b", cmd):
        toks = re.findall(r"\S+", cmd)
        if toks and path_protected(toks[-1]):
            deny("overwriting protected file '{}'".format(toks[-1]))
    for reason in lang_gate_denials(cmd):
        deny_lang(reason)
    sys.exit(0)

if tool.startswith("mcp__sqlite__"):
    if tool in ("mcp__sqlite__create_table",):
        deny("schema change via sqlite MCP (create_table)")
    if tool == "mcp__sqlite__write_query":
        query = tin.get("query") or ""
        # DBTOOL-001: in an armed apply-role session every direct applications
        # write (an INSERT in any variant, the B1 finalise UPDATE included) denies
        # with the record.py pointer — BEFORE the B1 allowance below can wave it
        # through; application_events writes and all reads stay as before.
        if _role_apply():
            q_up = query.strip().upper()
            if (role_writes_applications(query.strip())
                    or re.search(r"\bUPDATE\s+APPLICATIONS\b", q_up)):
                deny_record()
        # PORT-001 B1: the ONE finalise UPDATE shape (exact, single statement)
        # passes; every other UPDATE fails the INSERT gate below and denies with
        # the message this path always gave.
        if query_allowed_finalise_update(query):
            sys.exit(0)
        q = query.strip().upper()
        ok = re.match(r"^INSERT\s+INTO\s+(APPLICATIONS|APPLICATION_EVENTS)\b", q)
        if not ok or "OR REPLACE" in q or "ON CONFLICT" in q:
            deny("sqlite MCP write_query must be a plain INSERT INTO "
                 "applications/application_events (no OR REPLACE / ON CONFLICT / "
                 "UPDATE / DELETE / DDL)")
        # LANG-001: an applications INSERT needs the job's language stamp
        # (application_events rows are bookkeeping — never gated).
        for reason in lang_gate_denials(tin.get("query") or ""):
            deny_lang(reason)
        # PORT-001 B2: the suppression rules at INSERT time (applications only —
        # application_events rows are bookkeeping, never suppressed).
        if re.match(r"^INSERT\s+INTO\s+APPLICATIONS\b", q):
            for reason in suppression_denials(tin.get("query") or ""):
                deny_suppression(reason)
    sys.exit(0)

sys.exit(0)
