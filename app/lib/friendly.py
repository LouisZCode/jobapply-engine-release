"""app/lib/friendly.py — ERRORS-001 (owner, 2026-12-10): plain-language errors.

One shared helper for every error banner: `friendly_error(provider, raw, action)`
turns a RAW failure (a probe line, a key-test message, subprocess stderr) into

    {"message": one plain sentence + what to do,
     "details": the raw text, key values scrubbed, capped at 600 chars}

The page renders the message as the banner's main line and the raw text ONLY
inside a collapsed <details><summary>Details</summary> block (the template
escapes it; it is already scrubbed here). The known-error table lives in
docs/cm/web/contracts/connections.md; other pages reuse this helper later
(ERRORS-001 builds page by page — Connections first).

Matching is case-insensitive, most-specific class first (a Claude "please run
/login" must read as an expired login, not as a rejected key, even though the
raw line also says "Invalid API key"). Provider-specific sentences name the
provider the way the page does ("Z.ai (GLM) did not accept this key."); the
Claude-login and LinkedIn sentences are fixed (the owner's wording).
"""
import re

from . import keys

# The raw text never shows a key: every STORED key value is scrubbed, plus the
# common token shapes a provider may echo (Anthropic/OpenAI sk-…, Bearer …).
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9_\-.]{8,}", re.IGNORECASE),
)
_DETAILS_CAP = 600

# (class, regex) — FIRST match wins, so order is the priority.
_ERROR_CLASSES = (
    # The AI program itself is gone (pi / claude not on PATH).
    ("harness_missing", re.compile(
        r"command not found|executable file not found"
        r"|(?:^|\s)(?:pi|claude)(?:scratch)?:?\s*(?:not found|not installed)"
        r"|no such file or directory.*\b(?:pi|claude)\b", re.IGNORECASE)),
    # LinkedIn: the Chrome profile is signed out (checked BEFORE Claude's login —
    # its raw names LinkedIn itself).
    ("linkedin", re.compile(
        r"linkedin.*(not logged in|signed out|logged out)"
        r"|(not logged in|signed out|logged out).*linkedin", re.IGNORECASE)),
    # The Claude CLI's login is missing or expired.
    ("claude_login", re.compile(
        r"please run /login|not logged in|login expired|re-?authenticate", re.IGNORECASE)),
    # The model id is unknown / ambiguous / not offered by the provider.
    ("model_unknown", re.compile(
        r"is ambiguous|model not found|no such model|unknown model"
        r"|invalid model|not a valid model|does not exist(?:[.:].*model)?"
        r"|model .* (?:does not|doesn't) exist", re.IGNORECASE)),
    # Network / timeout — the provider never answered.
    ("timeout", re.compile(
        r"timed out|timeout|etimedout|econnreset|econnrefused|connection reset"
        r"|connection refused|name or service not known|temporary failure"
        r"|name resolution|unreachable|could not be reached|failed to establish"
        r"|network", re.IGNORECASE)),
    # The answer stopped at the output limit (worker_lib: "pi length: … cut off", TL-043).
    ("cut_off", re.compile(r"cut off before the end|output limit", re.IGNORECASE)),
    # The account has no credit / is over quota (credit words win over a bare 429).
    ("no_credit", re.compile(
        r"\b402\b|insufficient|quota|billing|credit|balance|exceeded your"
        r"|plan limit|run out|recharge|top up", re.IGNORECASE)),
    # Rate limited: 429 / too many requests WITHOUT credit words (TL-043).
    ("rate_limited", re.compile(
        r"\b429\b|rate.?limit|too many requests", re.IGNORECASE)),
    # The key itself was refused.
    ("key_rejected", re.compile(
        r"\b401\b|\b403\b|unauthorized|forbidden|invalid api[ _-]?key|invalid_api_key"
        r"|api key not valid|incorrect api key|no api key|rejected the key"
        r"|invalid request key|api key .*invalid|missing api key", re.IGNORECASE)),
)

# class -> (message template with {provider}, needs_provider)
_MESSAGES = {
    "key_rejected": ("{provider} did not accept this key. Check it and paste it again.", True),
    "no_credit": ("{provider} says your account has no credit left. Top it up, then try again.", True),
    "rate_limited": ("{provider} is limiting requests right now. Wait a minute, then try again.", True),
    "cut_off": ("The AI's answer was cut off before the end. Try again.", False),
    "timeout": ("{provider} did not answer in time. Check your internet connection and try again.", True),
    "model_unknown": ("This model is not available for {provider}. Pick another one from the list.", True),
    "harness_missing": ("The AI program is missing on this Mac. Run the setup again.", False),
    "claude_login": ("Your Claude login has expired. Log in again.", False),
    "linkedin": ("LinkedIn is not logged in. Click Connect and log in in the Chrome window.", False),
}


def _scrub(text):
    """Stored key values and common token shapes -> '<key>'. Defense in depth on
    top of the probe's own scrub: the details block must never carry a key."""
    text = text or ""
    for pid in keys.PROVIDERS:
        value = keys.get_key(pid)
        if value:
            text = text.replace(value, "<key>")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("<key>", text)
    return text


def friendly_error(provider, raw, action="connecting to"):
    """{message, details} for one raw failure. `provider` is the display name the
    page uses ("Z.ai (GLM)", "Claude", "LinkedIn"); `action` is the verb phrase the
    unknown class names ("testing", "opening" -> "Something went wrong while testing
    Z.ai (GLM)."). The raw text is never in the message — only in details."""
    raw_text = (raw or "").strip()
    for klass, pattern in _ERROR_CLASSES:
        if pattern.search(raw_text):
            template, needs_provider = _MESSAGES[klass]
            message = template.format(provider=provider) if needs_provider else template
            return {"message": message, "details": _scrub(raw_text)[:_DETAILS_CAP]}
    message = ("Something went wrong while {} {}. Try again; if it keeps happening, "
               "open Details and send them to us.").format(action, provider)
    return {"message": message, "details": _scrub(raw_text)[:_DETAILS_CAP]}


# ------------------------------------------------------------------
# ERRORS-001 on Profile (PAGES-001 step 4, ONEAI-001 steps 2-3): the Profile
# flow's OWN failure classes, checked BEFORE the provider table above (a CV
# whose PDF carries no text is not a provider problem). These belong to the
# app side of the two Profile text jobs (jobs.py: cv_extract, answer_bank):
# "no AI saved" is a start refusal, the other two arrive as a failed job's
# note (the thread's FAILED line / a dead worker_lib call). Everything else
# falls through to friendly_error() so a provider-level failure (key
# rejected, timeout, no credit…) still gets its plain provider sentence.
# Table documented in contracts/profile.md; unit-tested per class in
# test_friendly_errors.py.
# ------------------------------------------------------------------
_PROFILE_ERROR_CLASSES = (
    ("profile_no_ai", re.compile(
        r"no ai is saved|connect an ai first|no saved ai", re.IGNORECASE)),
    ("pdf_no_text", re.compile(
        r"no readable text|read enough text|readable text from that pdf"
        r"|image-based", re.IGNORECASE)),
    ("reply_unusable", re.compile(
        r"could not be used|wasn't usable|not usable|empty reply"
        r"|did not produce an output|unreadable", re.IGNORECASE)),
)

_PROFILE_MESSAGES = {
    "profile_no_ai": "Connect an AI first on the Connections page.",
    "pdf_no_text": "This PDF has no readable text (it may be a scan). Try another file.",
    "reply_unusable": "The AI's answer could not be used. Try again.",
}


def friendly_profile_error(raw, provider=None):
    """{message, details} for one Profile-flow failure (ERRORS-001 on Profile).
    The Profile classes are matched first; anything else is judged by the
    provider table via friendly_error() — `provider` is the saved AI's display
    name (_ai_badge's short name) so the sentence still names it. The raw text
    is never in the message — only in details, scrubbed + capped."""
    raw_text = (raw or "").strip()
    for klass, pattern in _PROFILE_ERROR_CLASSES:
        if pattern.search(raw_text):
            return {"message": _PROFILE_MESSAGES[klass],
                    "details": _scrub(raw_text)[:_DETAILS_CAP]}
    return friendly_error(provider or "the AI", raw_text, action="contacting")


# ------------------------------------------------------------------
# ERRORS-001 on the CV editor (CV-001 Phase A, 2026-12-11): the CV PDF
# render's own classes — no Chrome installed, or the render failed/timed
# out. The raw Chrome log goes under Details (cap_details) and nowhere
# else.
# ------------------------------------------------------------------


def friendly_cv_error(raw, chrome_missing=False):
    """{message, details} for a failed CV PDF render. Two known classes:
    Chrome missing gets its own sentence (the fix is installing Chrome);
    everything else — a crashed or killed Chrome, a bad print — keeps the
    try-again sentence with the raw text under Details."""
    if chrome_missing:
        return {"message": "The PDF could not be made: Google Chrome is not installed. "
                            "Install Chrome and try again.",
                "details": cap_details(raw)}
    return {"message": "The PDF could not be made. Try again; if it keeps happening, "
                       "open Details.",
            "details": cap_details(raw)}


# ------------------------------------------------------------------
# ERRORS-001 everywhere else (owner, 2026-12-11): the remaining areas — Home
# (setup warning, keep-awake, the system check), Schedule (activate / turn off,
# the Gmail setup, the writer test), the Don't-apply render step and the crash
# page. Same shape as the tables above: ONE plain sentence + what to do; the
# raw text only in details, scrubbed + capped. Unknown failures keep the ONE
# app-wide unknown wording (friendly_error's sentence, unchanged).
# ------------------------------------------------------------------

def cap_details(text):
    """The ONE way raw text goes into a Details block: scrubbed + capped at the
    shared 600-char limit. Every per-area helper and server.py's crash page use
    this, so no page can carry raw engine text (or a key) outside Details."""
    return _scrub((text or "").strip())[:_DETAILS_CAP]


# LOG-001 (2026-12-11): the app usage log (app/lib/activity.py) reuses the same
# scrub as Details, with its own caps: failure reasons are short (300), a crash's
# full traceback is allowed room to be useful (8000). Same rule as everywhere:
# stored key values and common token shapes never survive into the log.
REASON_CAP = 300
CRASH_CAP = 8000


def scrub_log(text, cap=REASON_CAP):
    """Raw failure text -> the app log: stored keys and token shapes scrubbed to
    '<key>', capped at `cap`. Never raises (empty/None in, empty out)."""
    try:
        return _scrub((text or ""))[:cap]
    except Exception:
        return (text or "")[:cap]


# --- Schedule: the guarded install/uninstall + Home's keep-awake -------------

# The guarded installer's refusal (a same-label plist from ANOTHER copy of the
# pipeline on this Mac) is the one case worth its own sentence — everything else
# is launchctl/pressure the user cannot name, so the per-kind sentence + Details
# is the answer.
_FOREIGN_PLIST_RE = re.compile(r"belongs to a different copy|REFUSED ", re.IGNORECASE)
_FOREIGN_PLIST_MESSAGE = ("A schedule with this name already belongs to another copy of "
                          "Job Apply on this Mac. Remove that copy's schedule first, "
                          "then try again.")

# kind -> the ONE sentence for that failure (the task's exact copy).
_SCHEDULE_SENTENCES = {
    "keep_awake": "The wake time could not be changed. Try again; if it keeps failing, restart the app.",
    "activate": "The daily run could not be turned on. Try again in a moment.",
    "repair": "The daily run could not be repaired. Try again; if it keeps failing, turn it off and on.",
    "turnoff": "The daily run could not be turned off. Try again in a moment.",
}


def friendly_schedule_error(raw, kind="activate"):
    """{message, details} for a failed launchd/keep-awake action. `kind` is one of
    the keys of _SCHEDULE_SENTENCES ("keep_awake" / "activate" / "turnoff"); the
    raw subprocess output (launchctl stderr, plist paths, the installer's step
    lines) never shows in the main line — only in Details."""
    raw_text = (raw or "").strip()
    if _FOREIGN_PLIST_RE.search(raw_text):
        return {"message": _FOREIGN_PLIST_MESSAGE, "details": cap_details(raw_text)}
    message = _SCHEDULE_SENTENCES.get(kind) or _SCHEDULE_SENTENCES["activate"]
    return {"message": message, "details": cap_details(raw_text)}


# --- Home: the one-time setup warning (the silent startup DB setup failed) ---

def friendly_setup_warning(result):
    """{message, details} for the startup banner Home shows when the silent first
    database setup failed (rare). The script's own output goes only to Details."""
    result = result or {}
    raw = "\n".join(part for part in (result.get("stdout"), result.get("stderr"),
                                       result.get("message")) if part).strip()
    return {
        "message": ("The app could not prepare its files when it started. Try restarting "
                    "the app; if it keeps happening, open Details and send them to us."),
        "details": cap_details(raw),
    }


# --- Home: the system check's parts, in the words the page shows -------------

# check id -> the plain sentence naming the part that failed (the raw detail —
# file paths, library text — goes only into the Details block of the red banner).
_SYSCHECK_WORDS = {
    "database": "The applications list could not be read",
    "browser_tool": "The browser tool did not start",
    "database_tool": "The database tool did not start",
}

# The saved AI's probe-tools failure, in plain words (the FAILED line's reason
# goes only into Details).
AI_TOOLS_FAILED_WORDS = "The AI did not answer"


def friendly_syscheck_words(check_id):
    """The plain words for one failed check (Home's red line + banner)."""
    return _SYSCHECK_WORDS.get(check_id, "A check did not finish")


# --- Schedule: the Gmail setup's ONE end message -----------------------------

# A reason that carries any of these shapes is library/engine text, never words a
# person wrote: it goes ONLY into Details and the step gets its plain sentence.
_RAW_REASON_RE = re.compile(
    r"traceback|exception|\berror:|\bhttp error|invalid_grant|refresherror"
    r"|\bapi error|\bjson\b|[{}]", re.IGNORECASE)

_GMAIL_STEP_WORDS = {
    "signin_wait": "sign-in",
    "reader_install": "installing the email reader",
    "gmail_test": "the Gmail test",
}

_GMAIL_STEP_SENTENCES = {
    "signin_wait": ("The Google sign-in did not finish. Set up Gmail again, and "
                    "finish the sign-in in the browser window that opens."),
    "reader_install": ("The email reader could not be installed. Try again in a "
                       "moment; if it keeps failing, restart the app."),
    "gmail_test": ("Gmail could not be checked. Try again in a moment; if it keeps "
                   "failing, set up Gmail again."),
}

# The sign-in WAIT's timeout reason is the owner's own fixed wording — it stays
# exactly as it is (server.py builds "Gmail setup stopped at sign-in: …" from it).
_GMAIL_SIGNIN_TIMEOUT_REASON = "the Google sign-in was not finished"


def reason_looks_raw(reason):
    """True when a short reason is library/engine text rather than plain words —
    used for the Gmail setup's end message AND for the not-set-up card's failed
    hint, so both always read the same."""
    reason = (reason or "").strip()
    return bool(reason) and (bool(_RAW_REASON_RE.search(reason)) or len(reason) > 160)


def friendly_gmail_setup(step, reason, force_raw=False):
    """{message, details} for the Gmail setup's ONE end message. Reasons that are
    already one short plain phrase keep the existing "Gmail setup stopped at
    <step>: <reason>." shape; raw ones (and every sign-in failure other than the
    fixed timeout wording) become the step's ONE plain sentence, the raw text
    only in Details."""
    reason_text = (reason or "").strip()
    if step == "signin_wait" and reason_text == _GMAIL_SIGNIN_TIMEOUT_REASON and not force_raw:
        return {"message": "Gmail setup stopped at sign-in: {}.".format(reason_text),
                "details": ""}
    if step == "signin_wait":
        # a consent failure's own last log line is engine text even when it looks
        # short ("token.json (access denied)") — always the plain sentence.
        force_raw = True
    if not force_raw and not reason_looks_raw(reason_text):
        step_word = _GMAIL_STEP_WORDS.get(step, step or "setup")
        message = "Gmail setup stopped at {}: {}.".format(step_word, reason_text or "it stopped")
        return {"message": message, "details": ""}
    message = _GMAIL_STEP_SENTENCES.get(step) or (
        "Something went wrong while setting up Gmail. Try again; if it keeps "
        "happening, open Details and send them to us.")
    return {"message": message, "details": cap_details(reason_text)}


def friendly_gmail_failed_hint(reason):
    """The not-set-up card's ONE hint after a failed Gmail test: a plain reason
    keeps the existing "The last test failed: <reason>" wording; a raw one gets
    the short plain sentence (its raw text already sits in the end banner's
    Details, so the hint carries none)."""
    reason_text = (reason or "").strip()
    if reason_looks_raw(reason_text):
        return "The last Gmail test did not go through. Set up Gmail again to retry."
    return "The last test failed: {}".format(reason_text or "no reason given")


# ------------------------------------------------------------------
# ERRORS-001 on the Application Dashboard (PAGES-001 step 5): the one failure the
# page can hit on its own — the applications database cannot be read (locked,
# damaged, unreadable). There is nothing worth classifying: whatever the cause,
# the recovery is the same sentence, and the raw sqlite text means nothing to a
# person. It goes only under Details, scrubbed + capped like every other area.
# ------------------------------------------------------------------


def friendly_dashboard_error(raw):
    """{message, details} for the dashboard's unreadable-database failure."""
    raw_text = (raw or "").strip()
    return {
        "message": ("The list of applications could not be read. Try again in a "
                    "moment; if it keeps happening, restart the app."),
        "details": _scrub(raw_text)[:_DETAILS_CAP],
    }
