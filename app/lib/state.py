"""app/lib/state.py — persistent app_state.json (gitignored) + live status checks.

Design note: the setup checklist never trusts app_state.json alone for anything that
has a real, checkable filesystem/binary signal (profile.yaml existing, user.env
existing, the DB file existing, the claude CLI on PATH, Chrome installed, a launchd
plist installed). app_state.json only stores the things that CANNOT be verified by
looking at the filesystem: the human's "I signed into LinkedIn" attestation, and the
cached result of the last `claude -p` probe (re-probing on every page load would be
slow and would spend real usage on every checklist glance).
"""
import glob
import json
import os
import re
import shutil
import threading
import urllib.error
import urllib.request
from datetime import datetime

from . import activity, paths, profile_io

DEFAULT_STATE = {
    # the 8 checklist steps (booleans; some are overridden by a live check — see
    # compute_status() below — this default only matters before the first save)
    "profile_saved": False,
    "rendered": False,
    "answer_bank_created": False,
    "cv_in_place": False,
    "db_initialized": False,
    "linkedin_confirmed": False,
    "claude_connected": False,
    "schedule_installed": False,
    # non-step settings
    "claude_probe_message": "",
    "claude_probe_checked_at": "",
    "linkedin_verified_at": "",
    "schedule_run_time": "05:01",
    "schedule_max_applies": 3,
    "schedule_mode": "prepare",
    # Documents page — the raw background text the user pasted (persisted so it survives
    # a reload); the current/last background job run (see app/lib/jobs.py), or None.
    "raw_background": "",
    "job": None,
    # Profile page — "fill my profile from my CV" (cv_extract job kind). profile_draft is
    # a flat form-field dict (same shape as profile_io.form_from_profile()'s output) used
    # only to pre-fill EMPTY fields; profile_draft_source is the uploaded PDF's filename,
    # shown in the pre-fill banner. Cleared on a successful profile save.
    "profile_draft": None,
    "profile_draft_source": "",
    # SYSCHECK-001 (2026-12-03): the app-open system check's last answer — the contract
    # payload {at, ok, checks} of actions.system_check(). Kept in memory in
    # server._SYSCHECK too; this copy is what survives a restart until the new
    # process's startup check overwrites it.
    "system_check": None,
    # SYSCHECK-001: the Claude connection's probe-tools verdict ({ok, line, at}) — set
    # only when a Claude probe (a real call) succeeded, cleared with the connection on
    # Disconnect. A key connection's verdict lives inside its key_test_results record.
    "claude_tools": None,
    # ANY-USER-001 /setup: the AI's suggestions from the CV (shown, never saved by
    # themselves), which CV was read, why a read failed, the unconfirmed answer
    # draft, and whether the test run finished.
    "setup_suggestion": None,
    "setup_suggest_for": "",
    "setup_suggest_error": "",
    "setup_suggest_open": False,
    "setup_answer_draft": "",
    "setup_test_done": False,
}


def load_state():
    if not os.path.isfile(paths.APP_STATE_FILE):
        return dict(DEFAULT_STATE)
    try:
        with open(paths.APP_STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return dict(DEFAULT_STATE)
    merged = dict(DEFAULT_STATE)
    merged.update(data or {})
    return merged


def save_state(state):
    os.makedirs(os.path.dirname(paths.APP_STATE_FILE), exist_ok=True)
    # Written beside the file and swapped in: a reader on another thread must never see a
    # half-written file (load_state would answer with the empty defaults).
    tmp = "{}.{}.tmp".format(paths.APP_STATE_FILE, threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, paths.APP_STATE_FILE)


# SYSCHECK-001: app_state.json is now written from a BACKGROUND THREAD too (the
# startup system check), not only from request handlers — so the load-modify-write
# in update_state needs to be atomic within this one process, or a route's write
# landing while the thread saves would be silently lost (seen live in the tests:
# the door's "Not now" dismissal vanished again). One lock, every writer funnels
# through update_state.
_STATE_LOCK = threading.Lock()


def update_state(**kwargs):
    with _STATE_LOCK:
        state = load_state()
        state.update(kwargs)
        save_state(state)
    return state


# ------------------------------------------------------------------------------
# Live checks (real filesystem / PATH state — not app_state.json)
# ------------------------------------------------------------------------------

def profile_exists():
    return os.path.isfile(paths.PROFILE_YAML)


def rendered_exists():
    return os.path.isfile(paths.USER_ENV)


def db_exists():
    return os.path.isfile(paths.APPLICATIONS_DB)


def claude_cli_path():
    return shutil.which("claude")


def pi_cli_path():
    """The pi coding-agent CLI, or None — the harness the engine's pi worker runs
    through (BRAIN-001b). Same lookup order worker_lib.sh uses: PATH first, then the
    install script's default location."""
    found = shutil.which("pi")
    if found:
        return found
    default = os.path.join(os.path.expanduser("~"), ".pi", "agent", "bin", "pi")
    return default if os.path.isfile(default) else None


_USAGE_LIMIT_RE = re.compile(r"limit reached|usage limit|rate limit|out of usage", re.I)
_USAGE_RESET_RE = re.compile(r"(?:resets?|try again)[^.]*?(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)", re.I)

# MULTI-001: mirror of actions.CDP_PORT (importing actions from here would be circular —
# actions imports state). Unset env = the same 9222 as always. BRAIN-003 Stage 3b: this
# is the CONFIGURED port and stays the fallback — the launcher may walk up to a free
# port and report the one it actually bound (PORT-001), see cdp_port() below.
_CDP_PORT = int(os.environ.get("JOBAPPLY_CDP_PORT", "9222"))


def reported_cdp_port():
    """BRAIN-003 Stage 3b: the port the engine's Chrome launcher last reported —
    launch_chrome.sh walks up from the configured port when it's taken and reports the
    port it actually bound, both as the LAST stdout line `CDP_PORT=<n>` and in the file
    paths.CDP_PORT_FILE (PORT-001). The run wrappers remove that file at the start of
    every run and the launcher rewrites it after every launch or reuse, so an existing
    file always names the port Chrome-Agent actually runs on. None when the file is
    absent or holds anything but a port number."""
    try:
        with open(paths.CDP_PORT_FILE, encoding="utf-8") as fh:
            text = (fh.read() or "").strip()
    except OSError:
        return None
    if not re.fullmatch(r"\d+", text):
        return None
    port = int(text)
    return port if 1 <= port <= 65535 else None


def cdp_port():
    """The port Chrome-Agent actually runs on: the launcher's last report when there
    is one, otherwise the configured port (_CDP_PORT above — env JOBAPPLY_CDP_PORT at
    import, default 9222)."""
    return reported_cdp_port() or _CDP_PORT


def claude_usage_hint():
    """Best-effort, honest signal about the user's Claude plan headroom. The CLI has no
    headless usage/allowance query, so this only reports what the app has actually
    observed: the most recent probe/job failure that looks like a plan-limit message.
    Deliberately reads ONLY claude_probe_message (not any job's log tail) — jobs.py
    imports this module, so importing jobs here to inspect a running job would be
    circular; the probe message alone is signal enough and keeps this simple."""
    st = load_state()
    msg = st.get("claude_probe_message", "") or ""
    if _USAGE_LIMIT_RE.search(msg):
        resets_match = _USAGE_RESET_RE.search(msg)
        return {
            "state": "limited",
            "detail": msg[:120],
            "resets": resets_match.group(1) if resets_match else "",
        }
    if st.get("claude_connected"):
        return {"state": "ok", "detail": "", "resets": ""}
    return {"state": "unknown", "detail": "", "resets": ""}


def chrome_installed():
    """Live check, re-run on every page view — so the moment the user installs Chrome,
    the next poll/refresh sees it and the app "continues" on its own (no restart).
    APP_TEST_NO_CHROME=1 fakes the not-installed state so the invite UI can be
    exercised on a machine that does have Chrome (test-only, same spirit as APP_TEST)."""
    if os.environ.get("APP_TEST_NO_CHROME") == "1":
        return False
    return any(os.path.isdir(p) for p in paths.CHROME_APP_CANDIDATES)


def linkedin_login_status(timeout=1.0, port=None):
    """Three-state read of the pipeline's dedicated Chrome-Agent profile (CDP port,
    see cdp_port() above — the launcher's reported port when there is one, else the
    configured one; an explicit `port` wins):
    "logged_in" (some page tab's URL starts with the LinkedIn feed — a logged-out visit
    to /feed redirects to a login page instead, so this is a reliable signed-in signal),
    "chrome_up" (the debug port answers but no feed tab yet), or "no_chrome" (port
    unreachable). The first time "logged_in" is observed, persists linkedin_confirmed so
    the badge stays green even after Chrome-Agent is later closed (the li_at cookie
    itself lives on in the Chrome profile regardless)."""
    port = port or cdp_port()
    if os.environ.get("APP_TEST") == "1":
        result = os.environ.get("APP_TEST_LINKEDIN", "no_chrome")
    else:
        try:
            with urllib.request.urlopen("http://127.0.0.1:{}/json".format(port), timeout=timeout) as resp:
                tabs = json.load(resp)
        except (urllib.error.URLError, OSError, ValueError):
            return "no_chrome"
        pages = [t for t in tabs if t.get("type") == "page"]
        feed_open = any((t.get("url") or "").startswith("https://www.linkedin.com/feed") for t in pages)
        result = "logged_in" if feed_open else "chrome_up"

    if result == "logged_in":
        first_time = not bool(load_state().get("linkedin_confirmed"))
        update_state(
            linkedin_confirmed=True,
            linkedin_verified_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        )
        if first_time:
            activity.log_event("linkedin", event="verified")
    return result


def qa_bank_exists():
    return os.path.isfile(paths.QA_BANK_MD)


def cv_pdfs():
    """Sorted list of PDF filenames currently in claude_applicator/data/ (empty if the
    directory doesn't exist yet — it's created on first upload/generation, not up front)."""
    if not os.path.isdir(paths.CV_DATA_DIR):
        return []
    return sorted(f for f in os.listdir(paths.CV_DATA_DIR) if f.lower().endswith(".pdf"))


def cv_pdf_exists():
    return bool(cv_pdfs())


# The plist templates' own header comments contain "--" (e.g. "--schedule"), which
# macOS's plist parser (launchd/plutil) tolerates but strict XML (Python's plistlib)
# rejects — so the user is read from the raw text, never via an XML parser.
_PLIST_USER_RE = re.compile(
    r"<key>EnvironmentVariables</key>\s*<dict>.*?<key>JOBAPPLY_USER</key>\s*"
    r"<string>([^<]*)</string>",
    re.DOTALL,
)


def _plist_user(path):
    """MULTI-002b: the user a launchd plist belongs to — its EnvironmentVariables
    JOBAPPLY_USER value, or None for the old single-user schedule (no env block).
    Never raises: an unreadable/foreign plist just reads as the old layout."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    m = _PLIST_USER_RE.search(text)
    if not m:
        return None
    user = m.group(1).strip()
    return user or None


def installed_launch_agent_plists():
    """launchd plists installed under ~/Library/LaunchAgents that look like this
    pipeline's — the old single-user names (com.<user>.jobapply.plist /
    com.<user>.jobhealth.plist) AND the per-user names (com.<user>.jobapply-<name>.plist
    / com.<user>.jobhealth-<name>.plist, MULTI-002b). Returns a sorted list of
    (path, user) pairs: user is the plist's EnvironmentVariables.JOBAPPLY_USER value,
    None for the old single-user schedule."""
    if not os.path.isdir(paths.LAUNCH_AGENTS_DIR):
        return []
    hits = []
    seen = set()
    for pattern in ("com.*.jobapply.plist", "com.*.jobapply-*.plist",
                    "com.*.jobhealth.plist", "com.*.jobhealth-*.plist"):
        for path in glob.glob(os.path.join(paths.LAUNCH_AGENTS_DIR, pattern)):
            if path in seen:
                continue
            seen.add(path)
            hits.append((path, _plist_user(path)))
    return sorted(hits)


def own_launch_agent_plists():
    """MULTI-002 review: the installed schedules that belong to whoever this process
    serves — the active user's per-user plists in user mode, the old single-user ones
    (no user) otherwise. Another person's schedule on the same Mac is not "installed"
    from this session's point of view, so Home and the Schedule page ignore it here."""
    wanted = os.environ.get("JOBAPPLY_USER") or None
    return [(p, u) for p, u in installed_launch_agent_plists() if u == wanted]


def application_connected():
    """BRAIN-003 Stage 3b, S5: "An AI connected" is true ONLY when the one connection
    answered the real call AND is the saved AI — llm.application_brain() hands back the
    saved option with its `verified` verdict (a key_test_results record with real_call
    AND ok, or Claude's own probe). An unverified stored key (saved before BRAIN-003)
    does not count; Connections then says to change the key to test it. Lazy llm import
    like readiness() does — llm imports this module."""
    from . import llm
    brain_id, _model, option = llm.application_brain()
    return bool(brain_id) and bool(option and option.get("verified"))


def compute_status():
    """Returns (status_dict, state_dict). status_dict has the 8 checklist keys, each
    a bool, computed by preferring a live check where one exists."""
    state = load_state()
    schedule_live = bool(own_launch_agent_plists())
    status = {
        "profile_saved": profile_exists(),
        "rendered": rendered_exists(),
        "answer_bank_created": qa_bank_exists(),
        "cv_in_place": cv_pdf_exists(),
        "db_initialized": db_exists(),
        "linkedin_confirmed": bool(state.get("linkedin_confirmed")),
        # BRAIN-001c: "some way of running applications is available" — the same rule
        # readiness() uses (BRAIN-001b). The key keeps its historical name: templates
        # and the tower read it. BRAIN-003 Stage 3b, S5: verified + saved only (see
        # application_connected() above).
        "claude_connected": application_connected(),
        "schedule_installed": schedule_live or bool(state.get("schedule_installed")),
    }
    return status, state


STEP_ORDER = [
    "profile_saved",
    "rendered",
    "answer_bank_created",
    "cv_in_place",
    "db_initialized",
    "linkedin_confirmed",
    "claude_connected",
    "schedule_installed",
]

STEP_LABELS = {
    "profile_saved": "Your info filled in",
    "rendered": "Instructions for the AI prepared from your info",
    "answer_bank_created": "Answer bank created (your answers, ready to type)",
    "cv_in_place": "CV in place (a PDF ready to send)",
    "db_initialized": "Application list initialized",
    "linkedin_confirmed": "LinkedIn signed in once",
    "claude_connected": "An AI connected",
    "schedule_installed": "Daily schedule installed",
}

STEP_LINKS = {
    "profile_saved": "profile",
    "rendered": "profile",
    "answer_bank_created": "documents",
    "cv_in_place": "documents",
    "db_initialized": "home",
    "linkedin_confirmed": "connections",
    "claude_connected": "connections",
    "schedule_installed": "schedule",
}


def readiness():
    """Ordered list of {key, label, ok, page} covering everything a REAL scheduled run
    needs — stricter than compute_status()'s checklist, which only checks that
    profile.yaml exists at all rather than that every required field actually has a
    value. "page" reuses STEP_LINKS's own short route names rather than a second
    mapping. schedule_installed itself is deliberately left out: this list is what
    gates installing the schedule, so it can't also depend on the schedule already being
    installed. Returns (items, ready) where ready = all(item["ok"] for item in items)."""
    st = load_state()

    profile = profile_io.load_profile()
    form = profile_io.form_from_profile(profile) if profile is not None else {}
    profile_complete = profile is not None and all(
        str(form.get(field) or "").strip() for field, _label in profile_io.REQUIRED_FIELDS
    ) and any(
        (q.get("query") or "").strip() and (q.get("location") or "").strip()
        for q in form.get("search_queries") or []
    )
    resume_rel = (form.get("resume_file") or "").strip()
    resume_ok = bool(resume_rel) and os.path.isfile(paths.engine_file(resume_rel))

    # Display order = the path a new user walks (ONBOARD-001, 2026-11-25): AI → your
    # info → CV → what a run prepares → LinkedIn last. `ready` is still "every item ok".
    items = [
        {
            # Intelligence gate (BRAIN-001b): the ONE saved AI counts only when it also
            # answered the real call (BRAIN-003 Stage 3b, S5) — application_connected().
            "key": "claude_connected",
            "label": STEP_LABELS["claude_connected"],
            "ok": application_connected(),
            "page": STEP_LINKS["claude_connected"],
        },
        {
            "key": "profile_saved",
            "label": "Your info: name, email, salary number and at least one job search",
            "ok": profile_complete,
            "page": STEP_LINKS["profile_saved"],
        },
        {
            "key": "resume_set",
            "label": "A CV chosen as the one to send",
            "ok": resume_ok,
            "page": STEP_LINKS["profile_saved"],
        },
        {
            "key": "rendered",
            "label": STEP_LABELS["rendered"],
            "ok": rendered_exists(),
            "page": STEP_LINKS["rendered"],
        },
        {
            "key": "answer_bank_created",
            "label": STEP_LABELS["answer_bank_created"],
            "ok": qa_bank_exists(),
            "page": STEP_LINKS["answer_bank_created"],
        },
        {
            "key": "cv_in_place",
            "label": STEP_LABELS["cv_in_place"],
            "ok": cv_pdf_exists(),
            "page": STEP_LINKS["cv_in_place"],
        },
        {
            "key": "db_initialized",
            "label": STEP_LABELS["db_initialized"],
            "ok": db_exists(),
            "page": STEP_LINKS["db_initialized"],
        },
        {
            "key": "linkedin_confirmed",
            "label": STEP_LABELS["linkedin_confirmed"],
            "ok": bool(st.get("linkedin_confirmed")),
            "page": STEP_LINKS["linkedin_confirmed"],
        },
    ]
    ready = all(item["ok"] for item in items)
    return items, ready
