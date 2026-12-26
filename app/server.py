#!/usr/bin/env python3
"""app/server.py — local setup web app for the job-application pipeline.

FastAPI app (served by uvicorn), bound to 127.0.0.1 only (see main() at the bottom —
never 0.0.0.0). No external network calls are made by this app itself; the few
subprocess calls it makes (render_templates.py, setup.sh, the Chrome launcher,
`claude -p`, launchctl, osascript) are the same commands documented in the repo's own
README/RUN.md, just triggered by a button instead of typed by hand. See app/lib/actions.py
for exactly what runs and app/lib/state.py for how the checklist statuses are computed.
The three background agent jobs (Documents-page answer bank + CV generation, and the
Profile page's "fill from my CV" extraction) are a further exception to "no side effects
beyond this app's own files" — see app/lib/jobs.py, which is to `claude -p` background
jobs what actions.py is to every other subprocess call.

Routes are grouped into six sections below (Home, Profile, Connections, Schedule,
Documents, Dashboard), each with a short comment banner — this file intentionally is NOT
split into an APIRouter per section: at this size a single file with clear sections is
easier to read than the indirection that split adds. Every route keeps its Flask-era path,
method, and handler function name — Starlette's Jinja2 `url_for` in the templates resolves
routes by function name, and route names default to the function name, so the templates
needed no route-reference changes, only the static-file helper (see layout.html).
"""
import os
import re
import json
import sqlite3
import hmac
import sys
import threading
import time
import html
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse  # noqa: E402
from fastapi.responses import FileResponse, PlainTextResponse, Response  # noqa: E402
import asyncio  # noqa: E402
from starlette.background import BackgroundTask  # noqa: E402
from starlette.concurrency import run_in_threadpool  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from fastapi.templating import Jinja2Templates  # noqa: E402

from lib import actions, activity, cv_data, cv_render, cv_sync, jobs, live, llm, onboarding, paths, profile_io, state, usage  # noqa: E402
from lib import mail_check, report_file, setup_page, telemetry_notice, usage_reports  # noqa: E402
from lib import credits, daily, dbschema, friendly, keys as key_store  # noqa: E402
from lib import decisions, rounds, single, words  # noqa: E402
from lib import ready as prepared_jobs  # noqa: E402
from lib import model_list, users  # noqa: E402

# Auto-setup: the database used to need a manual "Initialize" button on the home page.
# It's now created silently the first time the app starts, if it isn't there yet — see
# lifespan() below. The result is only kept around so home_context() can surface a
# banner if it FAILED; on success nothing is shown to the user, just a stdout log line.
_startup_init_result = None

# MULTI-002: the session cookie name (HttpOnly, SameSite=Strict, path=/ — see the
# login/logout routes). 62 is the exit code that asks run_app.sh's switch loop to
# restart the server for another user (or the login page).
SESSION_COOKIE = "ja_session"
SWITCH_EXIT_CODE = 62
# REOPEN-001: a DATED cookie survives the app being closed and reopened, so the window
# comes back as the last user without typing the password again (the token file on disk
# already persists across restarts; the max-age only bounds how long a cookie can sit
# in the browser before it stops being sent). The password is then only for switching.
SESSION_COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days, in seconds


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _startup_init_result
    # MULTI-002: login mode (JOBAPPLY_DATA unset) knows no user — nothing under the
    # engine directory may be read or written there, so the silent DB setup and the
    # column migration both wait until the loop restarts the server as a real user.
    if users.login_mode():
        yield
        return
    if not state.db_exists():
        result = actions.init_db()
        if result.get("ok"):
            print("[startup] created {} (first run).".format(paths.APPLICATIONS_DB))
        else:
            _startup_init_result = result
            print(
                "[startup] WARNING: automatic setup failed — {}".format(
                    (result.get("stderr") or result.get("message") or "unknown error").strip()
                )
            )
    # DATA-001: DBs created before the worker/model/ats_host columns existed get them
    # added here (idempotent ALTER TABLE ADD COLUMN; a fresh DB from schema.sql already
    # has them, so this is a no-op and adds nothing).
    dbschema.ensure_columns(paths.APPLICATIONS_DB)
    # PAGES-001 step 3 (2026-12-10): same at-start-up style — the ai_usage table (the
    # "AI usage" card on Connections reads its per-period totals from it).
    dbschema.ensure_usage_table(paths.APPLICATIONS_DB)
    # SYSCHECK-001: in user mode every app open checks that the database loaded and the
    # tools load — in a background thread (never blocking startup or a request); the
    # result lands in memory + app_state.json when it arrives. Login mode runs nothing
    # (nothing under a user's data may be read there).
    _syscheck_start()
    # MODELS-001: which models the user's provider offers now — at most once a day.
    model_list.refresh_soon()
    # MONITOR-001: the app was opened (at most one report a day; see lib/usage_reports.py).
    usage_reports.note()
    yield


app = FastAPI(lifespan=lifespan)
# MULTI-002 turned the "no login system at all" note on its head: there now is one
# (lib/users.py), but it stays as small as the shared-Mac threat model — a session
# cookie checked by the require_session middleware, no accounts machinery, no
# secret-key flash system (Flask's was never used and FastAPI has none to opt into).
templates = Jinja2Templates(directory=os.path.join(APP_DIR, "templates"))
# Cache-buster for static assets: the stylesheet's own mtime. Without this, browsers
# kept a stale cached style.css across app updates — new CSS classes (e.g. the ⓘ
# tooltips) silently never loaded and their hidden text rendered inline on the page.
templates.env.globals["static_version"] = int(
    os.stat(os.path.join(APP_DIR, "static", "style.css")).st_mtime
)
templates.env.globals["fmt_tokens"] = usage.fmt_tokens  # "1.2M" / "45k" in any template
app.mount("/static", StaticFiles(directory=os.path.join(APP_DIR, "static")), name="static")

# The 4-second poll endpoints would drown the activity log in identical lines — their
# meaningful transitions are logged as explicit events instead (linkedin_verified in
# state.py, job started/finished in jobs.py).
# STREAM-001 Stage B1 adds /runs/live — the Home page's live-feed poller, same
# 2-second rhythm as /jobs/status. SYSCHECK-001 adds /checks — Home's system-check
# poller, polled every 3 s only while a check runs. PAGES-001 step 2 adds
# /schedule/writer-test — the Schedule page's writer-test poller, same 3 s rhythm —
# and its follow-up adds /schedule/gmail-setup (the Gmail setup poller, same rhythm).
ACTIVITY_SKIP_PATHS = {"/jobs/status", "/runs/live", "/prereqs", "/connections/linkedin/status", "/checks", "/schedule/writer-test", "/schedule/gmail-setup", "/connections/test/status", "/profile/cv/ai-change/status"}


def _return_to_setup(request, response):
    """ANY-USER-001: /setup shows the Connections forms as they are; their action URLs
    carry ?return=setup, so the same handlers' redirects come back to /setup (one fixed
    target, never a URL from the request). Called from activity_log, NOT a middleware of
    its own: one more http layer kills POST /users/new's answer (see _inject_layoutcheck)."""
    location = response.headers.get("location") or ""
    if (request.query_params.get("return") == "setup" and response.status_code == 303
            and location.startswith("/connections")):
        response.headers["location"] = "/setup" + location[len("/connections"):]


@app.middleware("http")
async def activity_log(request: Request, call_next):
    started = time.time()
    # LOG-001: mark the page this request serves — events fired inside it (job
    # finalizers, verifications) inherit the page label for their log lines.
    page_token = activity.set_request_path(request.url.path)
    try:
        response = await call_next(request)
    finally:
        activity.reset_request_path(page_token)
    _return_to_setup(request, response)
    path = request.url.path
    # MULTI-002: in login mode nothing may be written anywhere (login_mode() gates
    # log_event itself) — the log waits for a user, like everything else.
    if not users.login_mode() and not path.startswith("/static") and path not in ACTIVITY_SKIP_PATHS:
        status = response.status_code
        fields = {
            "method": request.method,
            "path": path,
            "status": status,
            "ms": int((time.time() - started) * 1000),
        }
        if 300 <= status < 400:
            # LOG-001: a redirect logs WHERE it went — the target PATH only, never
            # its query string (a flash or ?provider=… has no business in the log).
            fields["to"] = urlsplit(response.headers.get("location") or "").path
        # LOG-001: 4xx answers are warn, 5xx error — the day's file reads as a story
        # with its failures visible at a glance (show_log.py --errors).
        activity.log_event(
            "request",
            level="error" if status >= 500 else "warn" if status >= 400 else "info",
            **fields,
        )
        if path not in ("/health", "/login", "/login/continue", "/logout"):
            usage_reports.note()  # a setup step may just have been finished
    return response


# MULTI-002: the session gate. It is defined AFTER activity_log above on purpose:
# Starlette runs the LAST-registered http middleware FIRST (add_middleware inserts at
# index 0), so this one wraps activity_log and a rejected request never reaches the
# logger at all. Login mode (JOBAPPLY_DATA unset) serves only the login page; user
# mode (JOBAPPLY_DATA + JOBAPPLY_USER, set by run_app.sh's switch loop) requires the
# session cookie; JOBAPPLY_DATA set without a user (tests, development, the old
# single-user way) is untouched — no login page, no gate.
@app.middleware("http")
async def require_session(request: Request, call_next):
    # RESP-001: the layout check's injection rides THIS middleware (APP_TEST +
    # ?layoutcheck=1 only) — see _inject_layoutcheck above for why it must not be
    # a middleware of its own.
    if (os.environ.get("APP_TEST") == "1"
            and request.query_params.get("layoutcheck") == "1"):
        # RESP-001 layout check (APP_TEST only): the session gate below still
        # decides; the measurement is only added on the way out (Manager review).
        _next = call_next

        async def call_next(req):
            return await _inject_layoutcheck(req, _next)
    path = request.url.path
    if path.startswith("/static"):
        return await call_next(request)
    if users.login_mode():
        if path in ("/health", "/login", "/users/new", "/logout"):
            return await call_next(request)
        return RedirectResponse("/login", status_code=303)
    active = users.active_user()
    if not active:
        return await call_next(request)
    # /login and the login page's Continue stay reachable with an expired session —
    # that page is the way back in (REOPEN-001). With a VALID cookie the /login route
    # itself redirects to / (Home), so there is no loop: / is served, not bounced.
    if path in ("/health", "/logout", "/login", "/login/continue"):
        return await call_next(request)
    if not users.session_valid(active, request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/login", status_code=303)
    return await call_next(request)


# RESP-001 (2026-12-12): the layout check's page measurement. APP_TEST ONLY, and
# only when the URL carries ?layoutcheck=1, the rendered HTML gets ONE inline
# <script> (app/static/layoutcheck.js) that measures the page at its window size
# and writes a JSON verdict into <script type="application/json" id="layoutcheck">
# for app/tools/layout_check.py to collect via headless Chrome --dump-dom. A real
# user's app (no APP_TEST) never sees this code path; a test server without the
# query parameter never sees it either — nothing about normal pages changes.
# NOTE: this runs as a branch INSIDE require_session below — NOT as its own
# @app.middleware. An extra BaseHTTPMiddleware layer outside the session gate
# made POST /users/new's exit-62 background task fire before uvicorn flushed the
# response body (the switch loop's browser answer died mid-flight).
_LAYOUTCHECK_JS = None  # read once, on first use


def _layoutcheck_script():
    global _LAYOUTCHECK_JS
    if _LAYOUTCHECK_JS is None:
        path = os.path.join(APP_DIR, "static", "layoutcheck.js")
        with open(path, "r", encoding="utf-8") as f:
            _LAYOUTCHECK_JS = f.read()
    return _LAYOUTCHECK_JS


async def _inject_layoutcheck(request: Request, call_next):
    response = await call_next(request)
    if 300 <= response.status_code < 400:
        # Follow the app's own redirects WITH the flag (e.g. / -> /onboarding,
        # /profile/cvs -> /profile), so the tool gets a verdict for the page
        # that actually renders. APP_TEST only, as everything here.
        location = response.headers.get("location")
        if location:
            sep = "&" if "?" in location else "?"
            response.headers["location"] = location + sep + "layoutcheck=1"
        return response
    ctype = response.headers.get("content-type", "")
    if not ctype.startswith("text/html"):
        return response
    body = b""
    async for chunk in response.body_iterator:
        body += chunk
    marker = b"</body>"
    idx = body.rfind(marker)
    if idx == -1:
        return response
    inject = ("<script>" + _layoutcheck_script() + "</script>").encode("utf-8")
    body = body[:idx] + inject + body[idx:]
    headers = {k: v for k, v in response.headers.items()
               if k.lower() not in ("content-length",)}
    return HTMLResponse(content=body.decode("utf-8"),
                        status_code=response.status_code,
                        headers=headers)


def render(request, name, ctx):
    """Every route funnels through this one helper. Starlette's Jinja2Templates signature is
    TemplateResponse(request, name, context) since 0.29; Starlette 1.x dropped the old
    (name, {"request": ...}) form — with it a fresh install died on its first page
    (ELECTRON-011 blocker, 2026-11-24). Jinja's url_for() reads the request from here."""
    return templates.TemplateResponse(request, name, ctx)


# ------------------------------------------------------------------------------
# ERRORS-001 (owner, 2026-12-11): an unexpected exception in ANY route never
# reaches a person as a raw 500 page or a traceback. One global handler renders
# the plain unknown sentence (the SAME wording lib/friendly.py's unknown class
# uses — one wording app-wide) with the exception text ONLY inside the shared
# closed Details block (scrubbed + capped), and a link back to Home.
# ------------------------------------------------------------------------------

_CRASH_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Something went wrong · Job Apply</title>
<link rel="stylesheet" href="/static/style.css">
<script>
(function () {{ try {{ if (localStorage.getItem('ja-theme') === 'dark') document.documentElement.setAttribute('data-theme','dark'); }} catch (e) {{}} }})();
</script>
</head>
<body class="wizard-body">
<div class="wizard-frame">
  <header class="wizard-top">
    <div class="brand"><span class="brand-mark">JA</span>Job Apply</div>
  </header>
  <main class="wizard-card">
    <div class="wizard-hero">
      <h1>Something went wrong on this page.</h1>
      <p class="wizard-lede">Something went wrong while opening this page. Try again; if it keeps happening, open Details and send them to us.</p>
    </div>
    <div class="banner bad">
      <span class="banner-line">Something went wrong while opening this page. Try again; if it keeps happening, open Details and send them to us.</span>
      <details class="err-details"><summary>Details</summary><pre class="log">{details}</pre></details>
    </div>
    <p class="wizard-nav"><a class="btn" href="/">Back to Home</a></p>
  </main>
</div>
</body>
</html>"""


@app.exception_handler(Exception)
async def friendly_crash_page(request: Request, exc: Exception):
    """The last resort behind every route: a calm plain page, never a raw 500 or a
    traceback. Details carry the exception line(s) — scrubbed (no key material)
    and capped like every other Details block. LOG-001: the crash is also the ONE
    event a crash page used to lose — kind `crash`, level error, with the FULL
    traceback (scrubbed of key material, capped at 8000) into the day's app log,
    so what the person saw once is not lost with the page."""
    details = friendly.cap_details("".join(traceback.format_exception_only(type(exc), exc)))
    try:
        activity.log_event(
            "crash", level="error",
            method=getattr(request, "method", None),
            path=getattr(request, "url", None) and request.url.path or None,
            exc=type(exc).__name__,
            traceback=friendly.scrub_log(
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                friendly.CRASH_CAP),
        )
    except Exception:
        pass  # logging never breaks the app — the page still renders
    # Escaped: the exception text can carry a URL or user input (<, >, &, quotes).
    return HTMLResponse(_CRASH_PAGE.format(details=html.escape(details)), status_code=500)


# ------------------------------------------------------------------------------
# POST -> redirect -> GET. Every form POST below ends in a 303 redirect to its page, with
# the one-time message it wants shown stashed in _FLASH until that page's GET picks it up.
# This used to render the page straight from the POST — and the pages' own "job finished,
# reload to show the result" JavaScript then re-submitted the POST on reload, so one click
# on "Let Claude fill my profile" / "Run a test now" started a second (and third...) run the
# moment the first finished (seen live 2026-08-19: three back-to-back test runs, and a
# 64-second CV read whose output was deleted by its own accidental restart). A GET page has
# nothing to re-submit. _FLASH is a plain in-process dict: this is a single-user local app
# served by one uvicorn process, and a message lost to a server restart costs nothing.
# ------------------------------------------------------------------------------

_FLASH = {}


def flash(page, **payload):
    _FLASH[page] = payload


def flash_pop(page):
    return _FLASH.pop(page, None) or {}


def _log_reason(raw, cap=friendly.REASON_CAP):
    """LOG-001: a failure reason for the app log — scrubbed of key material and
    capped at 300 chars; None (dropped from the line) when there is nothing to
    say. A reason is a route/outcome word or a scrubbed engine line — NEVER a
    form value, personal data (CV text, profile fields, emails) or a key."""
    return friendly.scrub_log(raw, cap) or None


def redirect(page_or_route, anchor="", query=""):
    """303 to a page — accepts either a PAGE_ROUTE_NAMES key ("profile") or a route name.
    BRAIN-003: `query` (a ready "?change=<provider>" string) lands BEFORE the anchor, so
    a failed Change can reopen the page with that provider's key input revealed."""
    route_name = PAGE_ROUTE_NAMES.get(page_or_route, page_or_route)
    return RedirectResponse(url=url_path(route_name) + query + anchor, status_code=303)


# ------------------------------------------------------------------------------
# Shared context
# ------------------------------------------------------------------------------

def base_context(active):
    status, _st = state.compute_status()
    steps = [
        {
            "key": key,
            "label": state.STEP_LABELS[key],
            "done": status[key],
            "link": state.STEP_LINKS[key],
        }
        for key in state.STEP_ORDER
    ]
    return {
        "active": active,
        # MULTI-002: who is logged in — layout.html's sidebar row (hidden when None,
        # e.g. the old single-user way where no user was ever named).
        "current_user": users.active_user(),
        "status": status,
        "steps": steps,
        "steps_done": sum(1 for s in steps if s["done"]),
        "steps_total": len(steps),
    }


# ------------------------------------------------------------------------------
# SYSCHECK-001 (owner decision 2026-12-03): the program checks ITSELF — that the
# database loaded correctly and that the tools load — by running the engine's
# system_check.py in a background thread (never blocking startup or a request).
# The result is kept in memory AND in app_state.json (key system_check, with the
# answer's own "at"). PAGES-001 1.1 (owner decision 2026-12-10): the check runs
# ONCE A DAY — startup and Home's render start it only when no answer is stored
# or the stored answer is not from today; POST /checks/run always forces one.
# Whether the AI can SEE the tools is a different check (probe-tools, ONE real
# model call): the Connections routes run it right after a connection's real call
# succeeded, and the daily check runs ONE for the saved application AI after
# system_check.py (owner decision 2026-12-10 — this replaces the old "probe-tools
# never on app open" rule).
# ------------------------------------------------------------------------------

_SYSCHECK = {"running": False, "result": None}
_SYSCHECK_LOCK = threading.Lock()

# check id -> the name Home's line uses for the PASSED parts ("database ok"); a
# FAILED part is named in the plain words of lib/friendly.py (ERRORS-001).
_SYSCHECK_LABELS = {
    "database": "database",
    "browser_tool": "browser tool",
    "database_tool": "database tool",
}


def _syscheck_failed_part(result):
    """ERRORS-001 on Home: the FIRST failed check as (plain_words, raw_details).
    Plain words name the part ("The database tool did not start"); the check's own
    detail (file paths, library text) is ONLY for the banner's Details block,
    scrubbed + capped. Skipped checks (ok null) are never failures. Falls back to
    the payload's error field (the JSON answer line itself could not be read)."""
    for check in result.get("checks") or []:
        if check.get("ok") is False:
            return (friendly.friendly_syscheck_words(check.get("id")),
                    friendly.cap_details(check.get("detail")))
    err = (result.get("error") or "").strip()
    return (("The system check could not run", friendly.cap_details(err))
            if err else (None, ""))


def _tools_verdict_text(line):
    """The part of a probe-tools line the cards show: "ok (browser 23, database 6)"
    after "sees the tools:", or the reason after "FAILED (<worker>/<model>): ".
    Falls back to the whole (already scrubbed) line."""
    m = re.search(r"sees the tools: (ok \([^)]*\))", line or "")
    if m:
        return m.group(1)
    m = re.search(r"\[probe-tools\] FAILED \([^)]*\): (.*)$", line or "", re.M)
    if m:
        return m.group(1).strip()
    return (line or "").strip() or None


def _ai_tools_record():
    """The SAVED AI connection's stored probe-tools record ({ok, line, at}) or None:
    key_test_results[<provider>]["tools"] for a key connection, state's claude_tools
    for Claude. Only ever written right after that connection's real call succeeded."""
    brain_id, _model, _option = llm.application_brain()
    if not brain_id:
        return None
    if brain_id == "claude":
        return state.load_state().get("claude_tools")
    return ((state.load_state().get("key_test_results") or {}).get(brain_id) or {}).get("tools")


def _ai_tools_failed_text():
    """Home's extra line entry when the saved AI's stored tools verdict failed —
    plain words now (ERRORS-001): "The AI did not answer" (its FAILED line's
    reason goes only into Details — _ai_tools_failed_details). None when it
    passed, is missing, or no AI is saved."""
    record = _ai_tools_record()
    if record and record.get("ok") is False:
        return friendly.AI_TOOLS_FAILED_WORDS
    return None


def _ai_tools_failed_details():
    """The saved AI's failed tools verdict's raw line, scrubbed + capped — ONLY for
    the Details block (home.html), never in the main line."""
    record = _ai_tools_record()
    if record and record.get("ok") is False:
        return friendly.cap_details(
            _tools_verdict_text(record.get("line")) or "the check did not answer")
    return ""


def _ai_tools_ok():
    """True when the saved AI's stored tools verdict PASSED — the line's "· AI ok"
    part (PAGES-001 1.1). False/None when it failed, is missing, or no AI is saved."""
    record = _ai_tools_record()
    return bool(record and record.get("ok"))


def _store_tools_verdict(provider_or_claude, tools, is_claude=False):
    """SYSCHECK-001: keep a probe-tools verdict WITH the connection it belongs to —
    key_test_results[<provider>]["tools"] = {ok, line, at} (the record's other keys
    untouched), or state's claude_tools for the Claude connection."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    verdict = {"ok": bool(tools.get("ok")), "line": tools.get("line") or "", "at": now}
    if is_claude:
        state.update_state(claude_tools=verdict)
    else:
        results = state.load_state().get("key_test_results") or {}
        if provider_or_claude in results:
            results[provider_or_claude]["tools"] = verdict
            state.update_state(key_test_results=results)


def _syscheck_run_and_store():
    """The background thread's body: run the check ONCE, keep the answer in memory and
    in app_state.json, then let the saved application AI answer ONE real probe-tools
    call (PAGES-001 1.1, owner decision 2026-12-10) so the line's "AI tools" part is
    fresh too. Never raises — a check that somehow throws still stores a
    contract-shaped failure, because the line must always say something.
    The running flag flips LAST, after the AI probe's verdict is stored — the same
    rule the writer-test/gmail/login-waiter slots follow: the /checks poller reads
    running=false as "done, everything is in place", so the probe must already have
    happened when it does (a race here once left the daily AI probe uncounted)."""
    try:
        result = actions.system_check()
    except Exception as exc:  # never let the checker take the server down
        import datetime
        result = {
            "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "ok": False, "checks": [], "error": str(exc)[:200],
        }
    try:
        state.update_state(system_check=result)
    except OSError as exc:
        print("[syscheck] could not persist the result: {}".format(exc))
    _daily_ai_tools_check()
    with _SYSCHECK_LOCK:
        _SYSCHECK["result"] = result
        _SYSCHECK["running"] = False
    activity.log_event("system_check", ok=bool(result.get("ok")),
                       reason=(_syscheck_failed_part(result)[0] or "")[:200] or None)


def _daily_ai_tools_check():
    """PAGES-001 1.1 (owner decision 2026-12-10, replaces SYSCHECK-001's "probe-tools
    never on app open"): the daily check also checks the AI — when an application AI
    is saved, ONE real call via actions.probe_tools(worker, model), the same
    worker/model the Connections routes use for it (option["harness"] + the saved
    model), the verdict stored with _store_tools_verdict so the existing "AI tools"
    part reflects it. No AI saved -> nothing to call. APP_TEST keeps actions's stub.
    Runs in the background thread — never a request path."""
    brain_id, model, option = llm.application_brain()
    if not brain_id or not option:
        return None
    tools = actions.probe_tools(option["harness"], model)
    _store_tools_verdict(brain_id, tools, is_claude=(brain_id == "claude"))
    activity.log_event("action", name="probe_tools", ok=bool(tools.get("ok")),
                       trigger="daily_check", provider=brain_id,
                       worker=option["harness"], model=(model or "")[:80],
                       reason=None if tools.get("ok") else _log_reason(tools.get("line")))
    return tools


def _syscheck_stale():
    """True when today's answer is not stored yet: no stored result at all, or the
    stored result's local date (its "at"'s first ten characters) is not today. This
    is the once-a-day gate (PAGES-001 1.1) for the startup call and Home's render —
    POST /checks/run never asks."""
    result = state.load_state().get("system_check") or {}
    at = str(result.get("at") or "")
    return at[:10] != datetime.now().strftime("%Y-%m-%d")


def _syscheck_start(force=False):
    """Starts one background system check — a no-op while one is already running
    (POST /checks/run relies on this: one at a time). Without force=True (startup
    and Home's render, PAGES-001 1.1) it also stays a no-op when today's answer is
    already stored: once a day, not on every app open. True iff a new run started."""
    if not force and not _syscheck_stale():
        return False
    with _SYSCHECK_LOCK:
        if _SYSCHECK["running"]:
            return False
        _SYSCHECK["running"] = True
    threading.Thread(target=_syscheck_run_and_store, daemon=True, name="system-check").start()
    return True


def _syscheck_stored():
    """{running, result} — the in-memory answer when there is one; otherwise the last
    answer persisted in app_state.json (a fresh process's startup thread hasn't
    finished yet, which the running flag already covers)."""
    with _SYSCHECK_LOCK:
        if _SYSCHECK["result"] is not None or _SYSCHECK["running"]:
            return {"running": _SYSCHECK["running"], "result": _SYSCHECK["result"]}
    return {"running": False, "result": state.load_state().get("system_check")}


def _syscheck_view():
    """Everything Home's ONE line needs, server-side (the page's poller re-derives the
    same from GET /checks): while running just that; otherwise the stored answer as
    parts — "database ok" per passed check, the plain failure words (ERRORS-001:
    "The database tool did not start") per failed one, skipped checks (ok null) not
    shown at all — plus "The AI did not answer" from the saved AI's stored record
    when IT failed. failed_text is the banner's plain sentence; failed_details is
    the first failure's raw text, ONLY for the banner's Details block."""
    stored = _syscheck_stored()
    if stored.get("running"):
        return {"running": True, "ok": None, "at_hhmm": "", "parts": [],
                "line_class": "off", "line_text": "System check running…",
                "failed_text": None, "failed_details": ""}
    result = stored.get("result")
    if not result:
        return {"running": False, "ok": None, "at_hhmm": "", "parts": [],
                "line_class": "off", "line_text": "System check has not run yet.",
                "failed_text": None, "failed_details": ""}
    parts = []
    failed_text, failed_details = _syscheck_failed_part(result)
    for check in result.get("checks") or []:
        if check.get("ok") is True:
            label = _SYSCHECK_LABELS.get(check.get("id"), check.get("id") or "check")
            parts.append({"ok": True, "text": "{} ok".format(label)})
        elif check.get("ok") is False:
            parts.append({"ok": False,
                          "text": friendly.friendly_syscheck_words(check.get("id"))})
    ai_tools = _ai_tools_failed_text()
    if ai_tools:
        parts.append({"ok": False, "text": ai_tools})
        if failed_text is None:
            failed_text, failed_details = ai_tools, _ai_tools_failed_details()
    elif _ai_tools_ok():
        parts.append({"ok": True, "text": "AI ok"})
    at = str(result.get("at") or "")
    return {
        "running": False,
        "ok": bool(result.get("ok")) and not ai_tools,
        "at_hhmm": at[11:16] if len(at) >= 16 else at,
        "parts": parts,
        "line_class": "bad" if (failed_text or ai_tools) else "on",
        "line_text": "System check {} · {}".format(
            at[11:16] if len(at) >= 16 else at,
            " · ".join(p["text"] for p in parts)) if parts else "System check {}".format(
                at[11:16] if len(at) >= 16 else at),
        "failed_text": failed_text,
        "failed_details": failed_details,
    }


@app.get("/checks")
async def checks():
    """Home's system-check poller (every 3 s, only while running). The payload is the
    engine's contract answer; ai_tools is Home's extra "AI tools: missing …" entry
    from the saved connection's stored record, or null; ai_ok is the same record's
    PASS — the line's "· AI ok" part (PAGES-001 1.1), or false."""
    stored = _syscheck_stored()
    return JSONResponse({
        "running": bool(stored.get("running")),
        "result": stored.get("result"),
        "ai_tools": _ai_tools_failed_text(),
        "ai_tools_details": _ai_tools_failed_details(),
        "ai_ok": _ai_tools_ok(),
    })


@app.post("/checks/run")
async def checks_run():
    """Home's "Check again": re-runs the check in the background (one at a time — a
    second click while one runs just comes back to Home) and answers 303. Forced:
    the button exists exactly so the user can retry NOW, regardless of the
    once-a-day gate (PAGES-001 1.1)."""
    started = _syscheck_start(force=True)
    activity.log_event("action", name="system_check_run", ok=True, already_running=not started)
    return redirect("home")


# ------------------------------------------------------------------------------
# HOME (PAGES-001 step 1, owner plan 2026-12-10) — top to bottom: three status
# lines (title + a check when done, title + one muted hint when not — no buttons,
# the left bar is the way), the run card ("Ready to run" + what a run will use, or
# "Not ready yet" + what's missing), the "Live run" card, the keep-awake switch
# (switchable only once a daily schedule is installed), and the system check at
# the BOTTOM (one line, red + "Check again" when the last check failed).
# ------------------------------------------------------------------------------

def _default_cv_title():
    """The profile's default CV (resume_file) as the run card shows it: the file name
    without folder and ".pdf" — "data/Jane_Doe_Data_2026.pdf" -> "Jane_Doe_Data_2026".
    "no CV chosen" when nothing is set (PAGES-001 1.4)."""
    profile = profile_io.load_profile()
    rel = ((profile or {}).get("resume_file") or "").strip()
    if not rel:
        return "no CV chosen"
    name = os.path.basename(rel.replace("\\", "/"))
    return name[:-4] if name.lower().endswith(".pdf") else name

def _ai_badge(brain_id):
    """The short AI name + logo for a saved brain id — Home's run details row AND
    the Schedule page's writer card (PAGES-001 step 2) — ONE mapping, two pages.
    Short name only (no model id, no "(GLM)": the model is chosen in Connections,
    PAGES-001 owner answer 3); unknown/none → no logo and the plain name "AI"."""
    badges = {
        "zai": {"name": "Z.ai", "logo": "zai.svg", "logo_class": "logo-zai"},
        "claude": {"name": "Claude", "logo": "claude.svg", "logo_class": "logo-claude"},
        "codex": {"name": "Codex", "logo": "openai.svg", "logo_class": "logo-openai"},
        "openrouter": {"name": "OpenRouter", "logo": "openrouter.svg", "logo_class": "logo-openrouter"},
    }
    return badges.get(brain_id, {"name": "AI", "logo": "", "logo_class": ""})


def _readiness_three(status, brain_id=None, brain_option=None):
    """The three readiness truths Home's status strip shows (PAGES-001 1.2/1.3) and
    the Schedule page's Activate button gates on (5.1) — ONE rule, two pages.
    Truth sources: AI connection = the AI saved for applications is available AND
    verified (llm.application_brain() — the same source as Connections' "Your AI
    for applications"; application_brain() only returns an option when available,
    verified is the option's save-time real-call verdict); Personal data = the
    same rule as the sidebar's Profile dot; Job board = linkedin_confirmed."""
    if brain_id is None or brain_option is None:
        brain_id, _model, brain_option = llm.application_brain()
    ai_ok = bool(brain_id) and bool(brain_option) \
        and bool(brain_option.get("available")) and bool(brain_option.get("verified"))
    personal_ok = bool(status["profile_saved"] and status["rendered"]
                       and status["answer_bank_created"] and status["cv_in_place"])
    return [
        {"label": "AI connection", "done": ai_ok, "hint": "Update your connections"},
        {"label": "Personal data", "done": personal_ok, "hint": "Update your profile"},
        {"label": "Job board connection", "done": bool(status["linkedin_confirmed"]),
         "hint": "Update your connections"},
    ]


def home_context():
    ctx = base_context("home")
    status = ctx["status"]

    # PAGES-001 1.2/1.3: the three status lines, in this order and wording (the one
    # rule lives in _readiness_three above — the Schedule page reuses it).
    brain_id, brain_model, brain_option = llm.application_brain()
    ctx["status_items"] = _readiness_three(status, brain_id, brain_option)

    ctx["readiness_items"], ctx["ready"] = _readiness_with_hrefs()
    # ANY-USER-001: while setup is open Home shows ONE way forward instead of scattered
    # links. All steps done but still not ready → the old missing-items list explains it.
    ctx["setup_steps"], ctx["setup_current"] = ([], None) if ctx["ready"] else setup_page.steps()
    if ctx["ready"]:
        # PAGES-001 1.4 + the 2026-12-10 follow-up: row 1 under "Ready to run" is
        # horizontal — [logo] SHORT name, then [logo] LinkedIn (the one badge mapping
        # lives in _ai_badge above, shared with the Schedule writer card).
        badge = _ai_badge(brain_id)
        ctx["run_details"] = {
            "ai_short": badge["name"],
            "ai_logo": badge["logo"],
            "ai_logo_class": badge["logo_class"],
            "profile_label": _default_cv_title(),
        }
    ctx["keep_awake"] = actions.keep_awake_status()
    # PAGES-001 1.5 + the 2026-12-10 follow-up: the switch is DISABLED only when it
    # is OFF and no daily schedule is installed — turning ON needs the schedule's
    # pre-wake, turning OFF is always allowed. Keep-awake CAN be ON with no schedule
    # installed, and that state must look green and stay switchable.
    schedule_installed = bool(status["schedule_installed"])
    home_time = effective_run_time(state.load_state()["schedule_run_time"])
    ctx["schedule_verified"] = (not schedule_installed
                                or actions.schedule_verdict(home_time)["ok"])
    ctx["wake_mismatch"] = (schedule_installed
                            and actions.wake_mismatch(ctx["keep_awake"], home_time))
    ctx["keep_awake_locked"] = (not ctx["keep_awake"].get("on")) and not schedule_installed
    ctx["job_status"] = jobs.status()
    # STREAM-001 Stage B1: the "Live run" card reads its metadata (exists/run/started/
    # running) at render time; the lines themselves are fetched by the page's poller
    # from GET /runs/live, so this read never carries the feed into the HTML.
    ctx["live"] = live.read()
    ctx["run_control"] = live.control()
    ctx["round_busy"] = live.round_busy() or ctx["job_status"]["running"]
    st = state.load_state()
    ctx["daily"] = daily.summary(st, effective_run_time(st["schedule_run_time"]),
                                 (brain_id, brain_model, brain_option))
    ctx["mail_check"] = mail_check.summary()
    ctx["model_suggestion"] = llm.model_suggestion()
    # SYSCHECK-001: the one system-check line at the BOTTOM of the page.
    ctx["syscheck"] = _syscheck_view()
    _home_job_blocks(ctx)
    flashed = flash_pop("home")
    ctx["keep_awake_result"] = flashed.get("keep_awake_result")
    ctx["test_run_banner"] = flashed.get("test_run_banner")
    ctx["daily_run_error"] = flashed.get("daily_run_error")
    ctx["apply_error"] = flashed.get("apply_error")
    ctx["stop_banner"] = flashed.get("stop_banner")

    # Only ever populated when the silent startup database setup failed — see
    # lifespan() above. None (the common case) shows nothing on the page.
    # ERRORS-001: the page gets the plain sentence + Details, never the raw script
    # output in the open (friendly_setup_warning scrubs + caps).
    ctx["setup_warning"] = friendly.friendly_setup_warning(_startup_init_result) \
        if _startup_init_result else None
    return ctx


def url_path(route_name):
    """Plain "/path" for a route, without needing a Request (home_context has none)."""
    return app.url_path_for(route_name)


# state.readiness()'s "page" values reuse STEP_LINKS's short names (profile/documents/
# connections/home) — this is the one place that turns those into a real FastAPI route
# name, so home_context() and schedule_context() below share it instead
# of each inventing their own translation.
PAGE_ROUTE_NAMES = {
    "home": "home",
    "setup": "setup_page_view",
    # PAGES-001 step 4: "profile" is the GROUP landing (the CVs tab), "about" the
    # About you page (/profile/about — the old /profile form moved there).
    "profile": "profile_page",
    "about": "profile_about_page",
    "documents": "documents_page",
    "connections": "connections",
    "schedule": "schedule_page",
    "dashboard": "dashboard_page",
    "feedback": "feedback_page",
    "ready": "ready_page",
    "almost": "almost_page",
}

# Pages that include templates/_job_panel.html (and therefore show a Stop-button
# flash). The Profile group's two panels flash under "about" (About you) and "cvs"
# (CVs) — the keys their GET routes pop.
JOB_PANEL_PAGES = ("home", "about", "cvs", "documents", "ready", "almost", "setup")


def _readiness_with_hrefs():
    items, ready = state.readiness()
    for item in items:
        item["href"] = url_path(PAGE_ROUTE_NAMES[item["page"]])
    return items, ready


@app.get("/health")
async def health():
    # ELECTRON-008: identity marker for the tower's port-reuse check. The tower
    # reuses an already-serving port ONLY if this route says the server is ours —
    # a foreign app on the port must never get embedded in the tower window.
    # MULTI-002 adds "user" — the login page polls it to see when the switch loop
    # has restarted the server as the requested user (null = login page).
    # REOPEN-001 adds "pid" — the tower kills a leftover server by pid (an orphan
    # from an app that was closed would otherwise hold the port with no way to stop
    # it; every existing key stays, portIsOurs only reads "app").
    return {
        "status": "ok",
        "app": "jobapply",
        "user": users.active_user(),
        "pid": os.getpid(),
    }


# ------------------------------------------------------------------------------
# MULTI-002 — LOGIN / USERS / SWITCH. The shared-Mac front door. One process serves
# one user; switching is cooperative: write the next user (or "login") to
# <users dir>/.switch, answer the browser, then end the process (exit 62) so
# run_app.sh's loop restarts it with that user's env. The browser polls /health while
# that happens (see login.html). Nothing personal ships in the product: users and their
# data live under the users dir, outside the repo.
# ------------------------------------------------------------------------------

def switch_exit():
    """End this server process so the switch loop restarts it as <users dir>/.switch
    says. os._exit (not sys.exit): uvicorn must not unwind its signal machinery first —
    the response is already sent (this only ever runs as a response BackgroundTask).
    Module-level and name-based so tests can replace it with a no-op."""
    os._exit(SWITCH_EXIT_CODE)


def _login_context():
    names = users.list_users()
    return {
        "users": names,
        "active": users.active_user(),
        # Offered only to the FIRST user on a Mac that still has the old single-user
        # files — the note + checkbox are hidden as soon as anyone exists.
        "legacy": not names and users.legacy_setup_present(),
    }


@app.get("/login")
async def login_page(request: Request):
    # REOPEN-001: a valid cookie means this window is already the active user's —
    # straight to Home, no password asked (this is how the app reopens after it was
    # closed). Without a valid cookie the page is the way back in: "Logged in as
    # <name>" + Continue + Switch user (see login.html); in login mode it stays the
    # full picker as before.
    active = users.active_user()
    if active and users.session_valid(active, request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", _login_context())


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    name = users.clean_name(form.get("name"))
    password = form.get("password") or ""
    record = users.load(name) if users.name_ok(name) else None
    if record is None:
        # The pause is a small brake on guessing (a shared-Mac separator, not a vault);
        # awaited, never slept, so other requests are not stalled with it.
        await asyncio.sleep(0.4)
        return JSONResponse({"ok": False, "error": "No such user."})
    if not users.verify_password(record.get("password"), password):
        await asyncio.sleep(0.4)
        return JSONResponse({"ok": False, "error": "Wrong password."})
    return _switch_response(name, users.issue_session(name))


@app.post("/login/continue")
async def login_continue(request: Request):
    """REOPEN-001: the login page's Continue. The server already runs as the active
    user, so the right password only issues a fresh session + cookie — no .switch,
    no exit 62, no restart (that is the difference to POST /login above). Wrong
    password gets the same 0.4 s brake and a fixed-string error."""
    active = users.active_user()
    if not active:
        return JSONResponse({"ok": False, "error": "Nobody is logged in on this server."})
    form = await request.form()
    password = form.get("password") or ""
    record = users.load(active)
    if record is None:
        await asyncio.sleep(0.4)
        return JSONResponse({"ok": False, "error": "No such user."})
    if not users.verify_password(record.get("password"), password):
        await asyncio.sleep(0.4)
        return JSONResponse({"ok": False, "error": "Wrong password."})
    response = JSONResponse({"ok": True, "user": active})
    response.set_cookie(
        SESSION_COOKIE,
        users.issue_session(active),
        max_age=SESSION_COOKIE_MAX_AGE,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return response


@app.post("/users/new")
async def users_new(request: Request):
    form = await request.form()
    name = users.clean_name(form.get("name"))
    password = form.get("password") or ""
    confirm = form.get("confirm") or ""

    if not users.name_ok(name):
        return JSONResponse({"ok": False, "error": "Name must be 3-24 characters: lowercase letters, numbers, - or _."})
    if users.load(name) is not None:
        return JSONResponse({"ok": False, "error": "That name is already taken."})
    if len(password) < 4:
        return JSONResponse({"ok": False, "error": "Password must be at least 4 characters."})
    if password != confirm:
        return JSONResponse({"ok": False, "error": "The two passwords don't match."})

    # Decide BEFORE create(): once this user exists, this Mac is no longer user-less —
    # the legacy setup can only be adopted by the first one.
    may_adopt = not users.list_users() and users.legacy_setup_present()
    try:
        record = users.create(name, password)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)})
    if (form.get("adopt") or "").strip() == "on" and may_adopt:
        try:
            users.adopt_legacy(record["data_root"])
        except OSError as exc:
            # The user exists and can log in either way; adoption is a best-effort copy.
            print("[users] legacy adoption failed: {}".format(exc))
    return _switch_response(name, users.issue_session(name))


@app.post("/logout")
async def logout(request: Request):
    active = users.active_user()
    if active:
        users.clear_session(active)
    users.request_switch("login")
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/", samesite="strict")
    response.background = BackgroundTask(switch_exit)
    return response


def _switch_response(name, token):
    """The shared tail of a successful login/create: session token written, the switch
    file pointing at `name`, the cookie set, and exit 62 queued as a background task so
    the browser gets its JSON answer before the process ends."""
    users.request_switch(name)
    response = JSONResponse({"ok": True, "user": name})
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_COOKIE_MAX_AGE,  # REOPEN-001: the cookie survives a restart
        httponly=True,
        samesite="strict",
        path="/",
    )
    response.background = BackgroundTask(switch_exit)
    return response


@app.get("/")
async def home(request: Request):
    # Fresh install: no profile yet, the door was never finished AND not dismissed —
    # start at the door (two prompts, ONBOARD-001 2026-11-25) instead of a mostly-empty
    # home. "Open Job Apply" / "Not now" set a flag and land here for good; Home's
    # readiness list then guides the rest (PRODUCT_INVENTORY §H: the setup app IS the
    # onboarding).
    if (
        not state.profile_exists()
        and not state.load_state().get("onboarding_finished")
        and not state.load_state().get("onboarding_dismissed")
    ):
        return redirect("setup_page_view")
    # PAGES-001 1.1: the daily check. Startup already started one unless today's
    # answer is stored; this gated call is the backstop (a no-op while running or
    # when today's answer is stored — one check a day, never on every app open).
    _syscheck_start()
    return render(request, "home.html", home_context())


@app.post("/power/keep-awake")
async def power_keep_awake(request: Request):
    """Home page's one-click keep-awake toggle. The action runs FIRST, then
    home_context() is built — so the "on/off" state shown right after submitting is
    read back fresh from pmset, not assumed from what was requested.
    PAGES-001 1.5 + the 2026-12-10 follow-up (owner): ONLY turning ON needs an
    installed daily schedule (the pre-wake exists for the run) — turning OFF always
    goes through, because keep-awake can be ON while no schedule is installed. The
    page renders the switch disabled in exactly that one case; this is the second
    lock."""
    form = await request.form()
    turn = (form.get("turn") or "").strip()
    if turn == "on" and not state.compute_status()[0]["schedule_installed"]:
        activity.log_event("action", name="keep_awake", ok=False, turn=turn, reason="no schedule")
        flash("home", keep_awake_result={
            "ok": False, "stub": False, "returncode": None,
            "stdout": "", "stderr": "",
            "message": "Set up your schedule first.",
        })
        return redirect("home")
    run_time = effective_run_time(state.load_state().get("schedule_run_time", "05:01"))
    result = actions.set_keep_awake(turn == "on", run_time)
    if not result.get("ok"):
        # ERRORS-001: the canceled dialog keeps its own plain sentence (the user did
        # it on purpose); every other failure becomes the ONE keep-awake sentence,
        # the raw pmset/osascript output only in Details (scrubbed + capped).
        if result.get("message") == "You canceled the password dialog — nothing was changed.":
            result = {"ok": False, "stub": False, "message": result["message"], "details": ""}
        else:
            raw = "\n".join(part for part in (result.get("message"), result.get("stdout"),
                                               result.get("stderr")) if part).strip()
            fr = friendly.friendly_schedule_error(raw, kind="keep_awake")
            result = {"ok": False, "stub": bool(result.get("stub")),
                      "message": fr["message"], "details": fr["details"]}
    activity.log_event("action", name="keep_awake", ok=bool(result.get("ok")), turn=turn,
                       reason=None if result.get("ok") else
                       _log_reason(result.get("details") or result.get("message")))
    flash("home", keep_awake_result=result)
    return redirect("home")


@app.post("/run/now")
async def run_now(request: Request):
    """Run once with saved settings, independently of launchd activation."""
    form = await request.form()
    ok = False
    if live.round_busy() or jobs.is_running():
        error = "A run or another job is already in progress."
    elif not state.readiness()[1]:
        error = "Finish setup before starting a daily run."
    else:
        st = state.load_state()
        settings = daily.summary(st, effective_run_time(st["schedule_run_time"]),
                                 llm.application_brain())
        token = form.get("snapshot")
        if settings["error"]:
            error = settings["error"]
        elif (not isinstance(token, str) or not token.isascii()
              or not hmac.compare_digest(token, settings["token"])):
            error = "Your run settings changed. Review them and try again."
        elif settings["mode"] == "live" and form.get("confirm_live") != "yes":
            error = "Confirm the Live run before submitting applications."
        else:
            ok, error = jobs.start_daily_run_job()
    activity.log_event("action", name="daily_run", ok=ok, reason=_log_reason(error))
    if not ok:
        flash("home", daily_run_error=error)
    return redirect("home")


@app.post("/run/test")
async def run_test(request: Request):
    """Home page's "run a test now" button — one real, bounded rehearsal of the daily
    schedule (see jobs.start_test_run_job for exactly what that means and why it's safe
    to fire even while a real scheduled round could be running)."""
    if live.round_busy():
        ok, err = False, "A run is already in progress."
    else:
        ok, err = jobs.start_test_run_job()
    activity.log_event("action", name="test_run", ok=ok, reason=_log_reason(err))
    flash("home", test_run_banner={
        "ok": ok,
        "message": err or "Test run started. It finds one job and prepares one application "
                   "for review — nothing is submitted.",
    })
    return redirect("home")


@app.post("/run/stop")
async def run_stop(request: Request):
    """STOP-001 "Stop this run": the run that works now, also a scheduled one. The form names
    the run it was shown for, so an old page never stops a later run."""
    run = (await request.form()).get("run")
    ok = isinstance(run, str) and live.request_stop(run)
    activity.log_event("action", name="run_stop", ok=ok, reason=None if ok else "not running")
    flash("home", stop_banner={"ok": ok, "message": jobs.STOPPING if ok
                               else "That run had already ended."})
    return redirect("home")


@app.post("/jobs/stop")
async def jobs_stop(request: Request):
    """The Stop button on the shared job panel — ends whatever background job is running
    and sends the user back to the page they pressed it on (form field "back", one of the
    page route names; anything else falls back to Home)."""
    form = await request.form()
    back = (form.get("back") or "home").strip()
    # jobs.stop() may wait up to 5s for the process tree to go away — off the event loop,
    # so the other tab's 2-second status poll (and every other request) keeps flowing.
    ok, msg = await run_in_threadpool(jobs.stop)
    activity.log_event("action", name="job_stop", ok=ok,
                       reason=None if ok else _log_reason(msg))
    # Only the pages that carry the job panel (and read stop_banner) are valid return
    # targets; anything else lands on Home so the message is never silently lost.
    if back not in JOB_PANEL_PAGES:
        back = "home"
    flash(back, stop_banner={"ok": ok, "message": msg})
    return redirect(PAGE_ROUTE_NAMES[back])


# ------------------------------------------------------------------------------
# ONBOARDING — the door (ONBOARD-001, 2026-11-25): /onboarding is two prompts, nothing
# else — "Do you have these installed?" (verified live by onboarding.door_rows: yes →
# green "Okay", no → the official download link) and "Do you have a CV? Upload it now or
# skip." Everything else is guided from Home's readiness list. A fresh install (no
# profile.yaml, door never finished) gets Home redirected here once.
#
# The 9-step wizard it replaced (M2) keeps its routes below, reachable only at
# /onboarding/wizard and unlinked, until it is removed. All state lives in
# app_state.json's onboarding_* keys (see lib/onboarding.py) and all real writes go
# through the SAME functions the regular pages use (profile_io, actions, setup.sh) —
# onboarding is a UX layer, never a second write path.
# ------------------------------------------------------------------------------

_GMAIL_CONNECT_LOG = os.path.join(paths.JOBS_DIR, "gmail_connect.log")
_gmail_proc = {"proc": None}


def _start_gmail_connect():
    """Starts the EXISTING Gmail consent flow: lib/gmail_connect.py as a background
    subprocess (the default browser opens, one Google sign-in per token scope —
    token.json read-only first, then token_modify.json modify; the tokens land where
    gmail_auth reads them, under this user's data root). ONE process app-wide — the
    onboarding door's "Connect Gmail" and Schedule's "Set up Gmail" share this slot
    and this log; while one runs, a second start is a no-op (finish the sign-in
    first). Returns True iff a new process was started. APP_TEST: a labeled stub —
    no subprocess, no browser, nothing outside the repo."""
    if _gmail_proc["proc"] is not None and _gmail_proc["proc"].poll() is None:
        return False
    if actions.test_mode():
        print("[APP_TEST] skipped: Gmail connect — would run: python3 app/lib/gmail_connect.py")
        return True
    os.makedirs(paths.JOBS_DIR, exist_ok=True)
    fh = open(_GMAIL_CONNECT_LOG, "w", encoding="utf-8")
    import subprocess as _sp
    import sys as _sys
    venv_py = os.path.join(paths.APP_DIR, ".venv", "bin", "python3")
    _gmail_proc["proc"] = _sp.Popen(
        [venv_py if os.path.exists(venv_py) else _sys.executable,
         os.path.join(paths.APP_DIR, "lib", "gmail_connect.py")],
        cwd=paths.REPO_ROOT, stdin=_sp.DEVNULL, stdout=fh, stderr=_sp.STDOUT,
    )
    fh.close()
    return True


def _wizard_ctx(step_key, **extra):
    draft = onboarding.load_draft()
    try:
        step_index = onboarding.STEP_KEYS.index(step_key)
    except ValueError:
        step_index = draft["step"]
        step_key = onboarding.STEP_KEYS[min(step_index, len(onboarding.STEP_KEYS) - 1)]
        step_index = onboarding.STEP_KEYS.index(step_key)
    ctx = {
        "request": None,
        "steps": onboarding.STEPS,
        "steps_total": len(onboarding.STEPS),
        "step_index": step_index,
        "step_title": dict((k, t) for k, t, _p in onboarding.STEPS)[step_key],
        "f": draft["fields"],
        "l": draft["lists"],
        "background": draft["background"],
        "cv_pdfs": state.cv_pdfs(),
    }
    ctx.update(extra)
    return ctx


def _render_wizard(request, template, ctx):
    ctx["request"] = request
    return templates.TemplateResponse(request, "onboarding/" + template, ctx)


def _wizard_draft():
    return onboarding.load_draft()


@app.get("/onboarding")
async def onboarding_page(request: Request):
    """The old door's address (the tower menu, old redirects): the setup page now."""
    if state.load_state().get("onboarding_dismissed"):
        state.update_state(onboarding_dismissed=False)
    flashed = flash_pop("onboarding")
    if flashed:
        flash("setup", cv_banner={"ok": bool(flashed.get("cv_ok")), "message": flashed.get("cv_banner")})
    return redirect("setup_page_view")


@app.post("/onboarding/answer")
async def onboarding_answer(request: Request):
    """Yes / No on an installed-check row. The next view re-runs the live check: found →
    green "Okay"; said yes but not found → says so; said no → shows the download link."""
    form = await request.form()
    key = (form.get("key") or "").strip()
    answer = (form.get("answer") or "").strip()
    if key not in {row["key"] for row in onboarding.door_rows()} or answer not in ("yes", "no"):
        return redirect("onboarding_page")
    answers = dict(state.load_state().get("onboarding_answers") or {})
    answers[key] = answer
    state.update_state(onboarding_answers=answers)
    activity.log_event("onboarding", door=key, answer=answer)
    return redirect("onboarding_page")


@app.post("/onboarding/open")
async def onboarding_open():
    """"Open Job Apply": the door is done for good — Home guides the rest."""
    state.update_state(onboarding_finished=True)
    activity.log_event("onboarding", event="door_opened")
    return redirect("home")


@app.get("/onboarding/wizard")
async def onboarding_wizard(request: Request):
    # Retired as the entry point 2026-11-25 (ONBOARD-001); unlinked, kept until removed.
    # Entering the wizard revokes a previous "Not now" dismissal.
    if state.load_state().get("onboarding_dismissed"):
        state.update_state(onboarding_dismissed=False)
    draft = _wizard_draft()
    # Allow explicit ?to= navigation only backwards or to the saved position (no skipping ahead).
    target = request.query_params.get("to")
    index = draft["step"]
    if target in onboarding.STEP_KEYS:
        target_index = onboarding.STEP_KEYS.index(target)
        if target_index <= index or draft["finished"]:
            index = target_index
    step_key = onboarding.STEP_KEYS[min(index, len(onboarding.STEP_KEYS) - 1)]

    extra = {}
    if step_key == "prereqs":
        extra["checks"] = onboarding.prereq_checks()
    elif step_key == "claude":
        st = state.load_state()
        # ERRORS-001: the stored probe message is the CLI's raw answer — the retired
        # page shows ONE plain sentence (the shared provider mapping) and puts the
        # raw text ONLY in the Details block.
        raw_probe = str(st.get("claude_probe_message", "") or "").strip()
        probe_friendly = friendly.friendly_error("Claude", raw_probe,
                                                 action="connecting to") if raw_probe else None
        extra.update({
            "claude_ok": bool(st.get("claude_connected")),
            "claude_cli": state.claude_cli_path() is not None,
            "probe_friendly": probe_friendly,
            "probe_at": st.get("claude_probe_checked_at", ""),
        })
    elif step_key == "search":
        extra.update({
            "roles_text": request.query_params.get("roles_text") or draft["fields"].get("_roles_text", ""),
            "roles_location": draft["fields"].get("_roles_location", ""),
            "cv_banner": flash_pop("onboarding").get("cv_banner"),
        })
    elif step_key == "connect":
        extra.update({
            "linkedin_ok": bool(state.load_state().get("linkedin_confirmed")),
            # MULTI-002b: Gmail files are per-user — paths.shadow() is the user's copy
            # under the data root (where the app's upload + connect flow writes them);
            # unset = the engine directory, exactly as before.
            "gmail_ok": os.path.isfile(paths.shadow("claude_applicator/inbox_reader/token.json")),
            "gmail_needs_credentials": not os.path.isfile(paths.shadow("claude_applicator/inbox_reader/credentials.json")),
        })
    elif step_key == "finish":
        st = state.load_state()
        items, _ready = state.readiness()
        extra.update({
            "finished": draft["finished"] or state.profile_exists(),
            "assemble_log": st.get("onboarding_assemble_log", ""),
            "schedule_log": st.get("onboarding_schedule_log", ""),
            "readiness": items,
            "run_time": st.get("schedule_run_time", "05:01"),
        })
    return _render_wizard(request, step_key + ".html", _wizard_ctx(step_key, **extra))


@app.get("/onboarding/dismiss")
async def onboarding_dismiss():
    """"Not now — open the app": remember the dismissal so Home stops
    redirecting back here (fresh installs would otherwise bounce straight
    into the wizard again — the exact loop that made the link feel dead).
    Reopening the wizard from the sidebar/menu revokes it (onboarding_page)."""
    state.update_state(onboarding_dismissed=True)
    activity.log_event("onboarding", event="dismissed")
    return redirect("home")


@app.post("/onboarding/step")
async def onboarding_step(request: Request):
    form = await request.form()
    current = (form.get("step") or "").strip()
    if current not in onboarding.STEP_KEYS:
        return redirect("onboarding_wizard")
    index = onboarding.STEP_KEYS.index(current)

    draft = _wizard_draft()
    fields, lists = onboarding.absorb_form(form, draft)
    background = draft["background"]
    if current == "story":
        background = (form.get("background") or "").strip()

    next_index = min(index + 1, len(onboarding.STEPS) - 1)
    onboarding.save_draft(step=next_index, fields=fields, lists=lists, background=background)
    activity.log_event("onboarding", step=current, event="advanced")
    if onboarding.STEP_KEYS[next_index] == "finish" and state.profile_exists():
        # Returning to a finished setup — land on the finished view directly.
        pass
    return redirect("onboarding_wizard")


@app.post("/onboarding/prereqs/recheck")
async def onboarding_recheck(request: Request):
    # Shared by the door ("Re-check" after installing) and the retired wizard's prereq
    # page; both checks are live, so a reload is all a re-check needs.
    return redirect("onboarding_page")


@app.post("/onboarding/claude/probe")
async def onboarding_claude_probe(request: Request):
    result = actions.probe_claude()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    msg = (result.get("stdout") or result.get("stderr") or result.get("message") or "").strip()
    state.update_state(claude_connected=bool(result["ok"]), claude_probe_message=msg, claude_probe_checked_at=now)
    activity.log_event("onboarding", step="claude", event="probe", ok=bool(result["ok"]))
    return redirect("onboarding_wizard")


@app.post("/onboarding/claude/terminal")
async def onboarding_claude_terminal(request: Request):
    actions.open_terminal_for_claude_login()
    return redirect("onboarding_wizard")


@app.post("/onboarding/search/generate")
async def onboarding_search_generate(request: Request):
    form = await request.form()
    draft = _wizard_draft()
    fields, _lists = onboarding.absorb_form(form, draft, list_fields=())
    roles_text = (form.get("roles_text") or "").strip()
    location = (form.get("roles_location") or "").strip()
    remote_pref = draft["fields"].get("remote_preference", "remote")
    rows = onboarding.starter_queries(roles_text, location, remote_pref)
    if rows:
        lists = dict(draft["lists"])
        lists["sq_query"] = [r["query"] for r in rows]
        lists["sq_location"] = [r["location"] for r in rows]
        lists["sq_filters"] = [r["filters"] for r in rows]
        lists["sq_resume"] = [""] * len(rows)
        fields["_roles_text"] = roles_text
        fields["_roles_location"] = location
        onboarding.save_draft(fields=fields, lists=lists)
        activity.log_event("onboarding", step="search", event="generated", rows=len(rows))
    return redirect("onboarding_wizard")


@app.post("/onboarding/cv")
async def onboarding_cv_upload(request: Request):
    form = await request.form()
    upload = await _save_cv_upload(form.get("cv_pdf"))
    activity.log_event("onboarding", step="search", event="cv_upload", ok=upload["ok"])
    flash("onboarding", cv_banner=upload["message"], cv_ok=upload["ok"])
    return redirect("onboarding_wizard")


@app.post("/onboarding/story/from-cv")
async def onboarding_story_from_cv(request: Request):
    form = await request.form()
    filename = (form.get("cv_filename") or "").strip()
    if filename not in state.cv_pdfs():
        flash("onboarding", cv_banner="That file isn't in the CV pool anymore — refresh and try again.")
        return redirect("onboarding_wizard")
    try:
        from pypdf import PdfReader
        pdf_path = os.path.join(paths.CV_DATA_DIR, filename)
        text = "\n".join(page.extract_text() or "" for page in PdfReader(pdf_path).pages)
    except Exception:
        text = ""
    draft = _wizard_draft()
    if len(text.strip()) < 200:
        flash("onboarding", cv_banner="Couldn't read enough text from that PDF — paste your background by hand.")
    else:
        combined = (draft["background"] + "\n\n" + text) if draft["background"].strip() else text
        onboarding.save_draft(background=combined)
        flash("onboarding", cv_banner="Added text from {} — read it through below.".format(filename))
    activity.log_event("onboarding", step="story", event="from_cv", filename=filename)
    return redirect("onboarding_wizard")


@app.post("/onboarding/linkedin/launch")
async def onboarding_linkedin_launch(request: Request):
    result = actions.launch_linkedin_chrome()
    activity.log_event("onboarding", step="connect", event="linkedin_launch", ok=bool(result.get("ok")))
    return redirect("onboarding_wizard")


@app.post("/onboarding/gmail/credentials")
async def onboarding_gmail_credentials(request: Request):
    form = await request.form()
    upload = form.get("credentials")
    filename = getattr(upload, "filename", None) if upload is not None else None
    # MULTI-002b: the key file goes to the user's copy under the data root
    # (paths.shadow); unset = the engine directory, exactly as before.
    creds_path = paths.shadow("claude_applicator/inbox_reader/credentials.json")
    if not filename:
        flash("onboarding", cv_banner="No file selected.")
    elif not filename.lower().endswith(".json"):
        flash("onboarding", cv_banner="That doesn't look like the key file — it should be credentials.json.")
    else:
        data = await upload.read()
        import json as _json
        try:
            parsed = _json.loads(data)
            if "installed" not in parsed and "web" not in parsed:
                raise ValueError("not an OAuth client file")
        except ValueError:
            flash("onboarding", cv_banner="That file isn't a valid Google OAuth client key.")
        else:
            os.makedirs(os.path.dirname(creds_path), exist_ok=True)
            with open(creds_path, "wb") as fh:
                fh.write(data)
            activity.log_event("onboarding", step="connect", event="gmail_credentials_added")
            flash("onboarding", cv_banner="Key file added — you can connect Gmail now.")
    return redirect("onboarding_wizard")


@app.post("/onboarding/gmail/connect")
async def onboarding_gmail_connect(request: Request):
    # The shared starter above: ONE consent process app-wide (the Schedule page's
    # "Set up Gmail" uses the same flow — no second OAuth path exists).
    started = _start_gmail_connect()
    if started:
        activity.log_event("onboarding", step="connect", event="gmail_connect_started")
    return redirect("onboarding_wizard")


@app.get("/onboarding/gmail/status")
async def onboarding_gmail_status():
    proc = _gmail_proc["proc"]
    running = bool(proc is not None and proc.poll() is None)
    tail = ""
    if os.path.isfile(_GMAIL_CONNECT_LOG):
        try:
            with open(_GMAIL_CONNECT_LOG, encoding="utf-8", errors="replace") as fh:
                tail = "".join(fh.readlines()[-8:])
        except OSError:
            pass
    connected = os.path.isfile(paths.shadow("claude_applicator/inbox_reader/token.json"))
    return JSONResponse({"running": running, "connected": connected, "log": tail})


@app.post("/onboarding/finish")
async def onboarding_finish(request: Request):
    form = await request.form()
    draft = _wizard_draft()
    hh_mm = (form.get("run_time") or "").strip()
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", hh_mm):
        hh_mm = state.load_state().get("schedule_run_time", "05:01")

    errors, log_lines = onboarding.assemble(draft, hh_mm)
    schedule_log = ""
    if not errors:
        render_res = actions.render_schedule(hh_mm)
        install_res = actions.install_schedule()
        ok = bool(render_res.get("ok") and install_res.get("ok")
                  and actions.schedule_verdict(hh_mm)["ok"])
        lines = ["$ bash setup/setup.sh --schedule " + hh_mm,
                 (render_res.get("stdout") or "").rstrip(), (render_res.get("stderr") or "").rstrip(),
                 "$ (install launch agents)",
                 (install_res.get("stdout") or install_res.get("message") or "").rstrip(),
                 (install_res.get("stderr") or "").rstrip()]
        schedule_log = "\n".join(l for l in lines if l)
        state.update_state(
            schedule_run_time=hh_mm, schedule_mode="prepare", schedule_installed=ok,
            onboarding_schedule_log=schedule_log,
        )
        onboarding.save_draft(step=len(onboarding.STEPS) - 1)
        activity.log_event("onboarding", step="finish", event="finished", schedule_ok=ok)
    else:
        state.update_state(onboarding_assemble_log="\n".join(log_lines))
        onboarding.save_draft(step=onboarding.STEP_KEYS.index("search"))
        activity.log_event("onboarding", step="finish", event="assemble_failed",
                           level="error", errors=len(errors), reason="assemble")

    return redirect("onboarding_wizard")


# ------------------------------------------------------------------------------
# CV UPLOAD — shared by the Profile page ("fill from my CV") and the Documents page
# (the plain CV-pool upload). One validated save path into claude_applicator/data/,
# reused rather than duplicated: extension + %PDF- magic-byte + 15MB cap, numeric-suffix
# no-clobber naming. The Documents-page route below (documents_cv_upload) is the other
# caller.
# ------------------------------------------------------------------------------

MAX_CV_BYTES = 15 * 1024 * 1024
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_pdf_filename(name):
    base = os.path.basename(name or "").strip()
    base = _SAFE_FILENAME_RE.sub("_", base)
    base = base.strip("._") or "resume"
    if not base.lower().endswith(".pdf"):
        base += ".pdf"
    return base


def _unique_path(dirpath, filename):
    """Never clobbers an existing file with the same sanitized name — appends -2, -3, ..."""
    stem, ext = os.path.splitext(filename)
    candidate = filename
    n = 2
    while os.path.exists(os.path.join(dirpath, candidate)):
        candidate = "{}-{}{}".format(stem, n, ext)
        n += 1
    return os.path.join(dirpath, candidate)


async def _save_cv_upload(cv_pdf):
    # cv_pdf is a starlette.datastructures.UploadFile when a file was actually attached,
    # or None/empty-string when the field was left blank — duck-typed on .filename rather
    # than isinstance-checked so either shape is handled the same way Flask's
    # FileStorage-or-None used to be.
    filename = getattr(cv_pdf, "filename", None) if cv_pdf is not None else None
    if not filename:
        return {"ok": False, "message": "No file selected.", "path": None}
    if not filename.lower().endswith(".pdf"):
        return {"ok": False, "message": "Only .pdf files are accepted.", "path": None}
    data = await cv_pdf.read()
    if len(data) > MAX_CV_BYTES:
        return {"ok": False, "message": "File is larger than 15MB — pick a smaller PDF.", "path": None}
    if not data.startswith(b"%PDF-"):
        return {"ok": False, "message": "That file doesn't look like a real PDF (no %PDF header).", "path": None}
    os.makedirs(paths.CV_DATA_DIR, exist_ok=True)
    dest = _unique_path(paths.CV_DATA_DIR, _sanitize_pdf_filename(filename))
    with open(dest, "wb") as fh:
        fh.write(data)
    _adopt_default_resume(os.path.basename(dest))
    return {"ok": True, "message": "Uploaded {}.".format(os.path.basename(dest)), "path": dest}


def _adopt_default_resume(filename):
    """A saved profile that has no usable default resume yet takes the CV that was just
    uploaded — so "upload a CV" is all a user has to do for the run to have one. A
    profile that already names an existing PDF is left alone."""
    profile = profile_io.load_profile()
    if profile is None:
        return
    current = (profile.get("resume_file") or "").strip()
    if current and "CHANGEME" not in current and os.path.isfile(paths.engine_file(current)):
        return
    resume_path = "data/{}".format(filename)
    profile["resume_file"] = resume_path
    for q in (profile.get("job_search") or {}).get("search_queries") or []:
        if not (q.get("resume") or "").strip() or "CHANGEME" in (q.get("resume") or ""):
            q["resume"] = resume_path
    profile_io.save_profile_yaml(profile)
    activity.log_event("action", name="default_resume_adopted", ok=True, filename=filename)


# ------------------------------------------------------------------------------
# SETUP (ANY-USER-001 C7) — one page, five steps: CV, AI, LinkedIn, the jobs you
# want, try it. States come live from lib/setup_page.py. Steps 2 and 3 are the
# Connections forms and handlers (?return=setup), step 1 the CV pool upload and
# the CV creator, step 5 the test run.
# ------------------------------------------------------------------------------

def _setup_cv():
    """The CV the setup reads: the profile's default when it exists, else the newest."""
    rel = profile_io.default_resume_path(profile_io.load_profile(), state.cv_pdfs())
    return paths.engine_file(rel) if rel else ""


def _start_setup_suggest():
    pdf = _setup_cv()
    if not pdf:
        return
    ok, err = jobs.start_setup_suggest_job(pdf)
    activity.log_event("action", name="setup_suggest", ok=ok,
                       reason=None if ok else _log_reason(err))
    if ok:
        state.update_state(setup_suggestion=None, setup_suggest_error="",
                           setup_suggest_for=os.path.basename(pdf))
    elif not jobs.is_running():
        state.update_state(setup_suggestion=None, setup_suggest_error=err,
                           setup_suggest_for=os.path.basename(pdf))


def _harvest_setup_jobs():
    jobs.poll_api_jobs()
    jobs.status()
    setup_page.harvest_suggestion()
    setup_page.harvest_answer_draft()
    setup_page.harvest_test_run()


def setup_context(params, posted=None, errors=None):
    _harvest_setup_jobs()
    ctx = base_context("home")
    st = state.load_state()
    open_key = params.get("open")
    if not open_key and (params.get("provider") or params.get("edit")):
        open_key = "ai"
    job = jobs.current_job() or {}
    reading = job.get("name") == "setup_suggest" and job.get("status") == "running"
    if posted is not None or (not open_key and (st.get("setup_suggest_open") or reading)):
        open_key = "jobs"
    rows, current = setup_page.steps(open_key)
    opened = next((r["key"] for r in rows if r["open"]), None)

    # CV + AI ready and no profile yet: read the CV once, without a click.
    pdf = _setup_cv()
    if (opened == "jobs" and pdf and not state.profile_exists() and posted is None
            and st.get("setup_suggest_for") != os.path.basename(pdf)
            and state.application_connected() and not jobs.is_running()):
        _start_setup_suggest()
        _harvest_setup_jobs()
        st = state.load_state()

    ctx["setup_steps"] = rows
    ctx["current"] = current
    ctx["opened"] = opened
    ctx["cv_pdfs"] = state.cv_pdfs()
    ctx["problems"] = [r for r in onboarding.door_rows() if r["key"] != "ai" and not r["ok"]]
    flashed = flash_pop("setup")
    ctx["cv_banner"] = flashed.get("cv_banner")
    ctx["test_banner"] = flashed.get("test_banner")
    ctx["answer_banner"] = flashed.get("answer_banner")
    ctx["telemetry_banner"] = flashed.get("telemetry_banner")
    ctx["render_result"] = flashed.get("render_result")

    # Steps 2 and 3: the Connections page's own context and flash.
    conn = flash_pop("connections")
    ctx["action_name"] = conn.get("action_name")
    ctx["action_result"] = conn.get("action_result")
    _intelligence_context(ctx, params.get("provider"), params.get("edit") == "1")
    ctx["ai_label"] = _INTELLIGENCE_LABELS.get(llm.application_brain()[0], "")
    ctx["chrome_installed"] = state.chrome_installed()
    ctx["linkedin_connected"] = bool(st.get("linkedin_confirmed"))

    # Step 4.
    suggestion = st.get("setup_suggestion")
    ctx["suggestion"] = suggestion
    ctx["suggest_error"] = st.get("setup_suggest_error")
    ctx["errors"] = errors or []
    ctx["values"] = setup_page.form_values(suggestion, posted)
    ctx["cv_extras"] = setup_page.cv_extras(suggestion)
    ctx["empty_details"] = setup_page.empty_details()
    ctx["work_choices"] = setup_page.WORK_CHOICES
    ctx["levels"] = profile_io.EXPERIENCE_LEVELS
    ctx["ai_ready"] = state.application_connected()

    # Step 5.
    ctx["job_status"] = jobs.status()
    ctx["answers_saved"] = state.qa_bank_exists()
    ctx["answer_draft"] = "" if ctx["answers_saved"] else st.get("setup_answer_draft", "")
    ctx["test_done"] = bool(st.get("setup_test_done"))
    ctx["telemetry_on"] = telemetry_notice.enabled()
    ctx["notice"] = telemetry_notice
    return ctx


@app.get("/setup")
async def setup_page_view(request: Request):
    if state.load_state().get("onboarding_dismissed"):
        state.update_state(onboarding_dismissed=False)
    return render(request, "setup.html", setup_context(request.query_params))


@app.post("/setup/cv")
async def setup_cv_upload(request: Request):
    form = await request.form()
    upload = await _save_cv_upload(form.get("cv_pdf"))
    activity.log_event("action", name="cv_upload", ok=upload["ok"],
                       reason=None if upload["ok"] else _log_reason(upload.get("message")))
    flash("setup", cv_banner={"ok": upload["ok"], "message": upload["message"]})
    return redirect("setup")


@app.post("/setup/suggest")
async def setup_suggest(request: Request):
    """"Suggest from my CV" (and "Try again")."""
    state.update_state(setup_suggest_open=True)
    if not jobs.is_running():
        _start_setup_suggest()
    else:
        state.update_state(setup_suggest_error="Something else is still running. "
                           "Wait for it to finish, then try again.")
    return redirect("setup", "#step-jobs")


@app.post("/setup/jobs")
async def setup_jobs_save(request: Request):
    form = await request.form()
    _harvest_setup_jobs()
    errors, _profile = setup_page.save_jobs(
        form, state.load_state().get("setup_suggestion"), state.cv_pdfs())
    activity.log_event("action", name="setup_jobs_save", ok=not errors,
                       reason="validation" if errors else None)
    if errors:
        return render(request, "setup.html", setup_context({}, posted=form, errors=errors))
    render_result = actions.render_profile()
    activity.log_event("action", name="profile_save", ok=bool(render_result["ok"]),
                       reason=None if render_result.get("ok") else
                       _log_reason(render_result.get("details") or render_result.get("message")))
    state.update_state(profile_draft=None, profile_draft_source="", setup_suggest_open=False)
    flash("setup", render_result=render_result)
    # The answer bank is drafted from the CV; it is saved only on the user's click
    # (documents contract: the files change only through Save).
    pdf = _setup_cv()
    if pdf and not state.qa_bank_exists() and not jobs.is_running() and state.application_connected():
        ok, err = jobs.start_answer_bank_job(None, cv_pdf_path=pdf)
        activity.log_event("action", name="answer_bank_from_cv", ok=ok,
                           reason=None if ok else _log_reason(err))
    return redirect("setup")


@app.post("/setup/answers/draft")
async def setup_answers_draft(request: Request):
    pdf = _setup_cv()
    ok, err = jobs.start_answer_bank_job(None, cv_pdf_path=pdf) if pdf else (False, "Add your CV first.")
    activity.log_event("action", name="answer_bank_from_cv", ok=ok,
                       reason=None if ok else _log_reason(err))
    if err:
        flash("setup", answer_banner={"ok": False, "message": err})
    return redirect("setup", "#step-test")


@app.post("/setup/answers/save")
async def setup_answers_save(request: Request):
    form = await request.form()
    content = form.get("qa_bank_editor", "")
    if not content.strip():
        flash("setup", answer_banner={"ok": False, "message": "Nothing to save: the text is empty."})
    elif not state.qa_bank_exists():  # never over an answer bank saved meanwhile
        _save_answer_bank(content)
        flash("setup", answer_banner={"ok": True, "message": "Your answers are saved."})
    return redirect("setup", "#step-test")


@app.post("/setup/test")
async def setup_test(request: Request):
    if live.round_busy():
        ok, err = False, "A run is already in progress."
    else:
        ok, err = jobs.start_test_run_job()
    activity.log_event("action", name="test_run", ok=ok, reason=_log_reason(err))
    if ok:
        state.update_state(setup_test_done=False)
    else:
        flash("setup", test_banner={"ok": False, "message": err})
    return redirect("setup", "#step-test")


@app.get("/report-file")
def report_file_download():
    """MONITOR-002: the logs of the last 7 days as one zip (Home and Setup). A plain `def`:
    it reads and packs files, so it runs beside the event loop, not in it."""
    data = report_file.build()
    activity.log_event("action", name="report_file", ok=True)
    return Response(data, media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="{}"'.format(report_file.file_name()),
        "Cache-Control": "no-store"})


@app.post("/privacy/telemetry")
async def privacy_telemetry(request: Request):
    """The "Send usage statistics" switch: TELEMETRY in the user's run_config.txt."""
    form = await request.form()
    on = form.get("telemetry") == "on"
    ok = telemetry_notice.set_enabled(on)
    activity.log_event("action", name="telemetry_switch", ok=ok, on=on)
    back = "setup" if form.get("back") == "setup" else "connections"
    if not ok:
        flash(back, telemetry_banner="The switch could not be saved. Try again.")
    return redirect(back, "#privacy")


# ------------------------------------------------------------------------------
# PROFILE — PAGES-001 step 4 (owner plan, 2026-12-10). The group has three tabs in
# this order: CVs (THE LANDING, GET /profile) · About you (GET/POST /profile/about —
# the old /profile form; POST /profile still works for pages open across the move)
# · Background (/documents, the DOCUMENTS section below). The CVs tab lists the CV
# pool (row-list, the default marked, per-row Set as default + remove) and takes the
# uploads; About you and Background each have the "Fill from my CV" card, which shows
# WHICH saved AI will do it ("Reads with Z.ai", the ONE _ai_badge mapping — no
# picker, no model field: ONEAI-001) and starts the ONEAI-001 text jobs in
# app/lib/jobs.py (worker_lib text with the user's saved AI).
#
# profile_draft (app_state.json) holds a form_from_cv_extract()-shaped dict once a
# cv_extract job finishes — see _harvest_cv_extract_if_ready() below, called on every
# GET /profile/about so a reload right after the job completes (the polling JS in
# layout.html does exactly that) picks it up. A saved profile.yaml value always wins
# over a draft one (profile_io.merge_profile_draft); the draft itself is cleared on a
# successful save.
#
# CV-001 Phase B: the CVs tab's own read, cv_import, harvests the same way —
# _harvest_cv_import_if_ready() runs at the top of GET /profile, guarded by the job's
# own "harvested" flag so a reload never re-runs a finished read; on success it writes
# the sidecar + a new draft and the caller lands in the editor.
# ------------------------------------------------------------------------------


def _harvest_cv_extract_if_ready():
    """Called at the top of every GET /profile. Resolves a finished cv_extract job (if
    any) into app_state.json's profile_draft the first time it's seen done — the
    persisted job's own "harvested" flag guards against re-harvesting (and re-deleting an
    already-gone output file) on a later reload. A job that failed to run, or one that
    "succeeded" but left no readable output YAML, is a clear failure surfaced through the
    job's own error field — never a stored draft."""
    jobs.status()  # resolve running -> done/timeout as a side effect, same as any other poll
    job = jobs.current_job()
    if not job or job.get("name") != "cv_extract" or job.get("status") == "running":
        return
    if job.get("harvested"):
        return

    if not job.get("ok") or not os.path.isfile(paths.CV_EXTRACT_OUTPUT_YAML):
        tail = jobs.read_log_full(job.get("log_path")) or ""
        last_line = next((ln.strip() for ln in reversed(tail.splitlines()) if ln.strip()), "")
        reason = last_line or "the extraction job did not produce an output file."
        # ERRORS-001 on Profile: the user sees ONE plain sentence (the job panel's red
        # line reads harvest_error); the raw text stays in the job's log, under the
        # panel's Details. The agent's final text is never written to the activity log
        # — the prompt asks for a bare DONE/FAILED line, nothing enforces it, and a
        # chatty reply could quote the CV.
        friendly_reason = friendly.friendly_profile_error(
            reason, provider=jobs._ai_badge_name(job.get("brain")))
        activity.log_event(
            "job", name="cv_extract", event="harvest_failed", level="error",
            reason="no_output" if not last_line else ("failed_line" if last_line.upper().startswith("FAILED") else "unexpected_reply"),
        )
        state.update_state(job=dict(job, status="done", ok=False, harvested=True,
                                    harvest_error=friendly_reason["message"]))
        return

    try:
        filtered = profile_io.parse_cv_extract_yaml(paths.CV_EXTRACT_OUTPUT_YAML)
        draft = profile_io.form_from_cv_extract(filtered)
    except ValueError as exc:
        os.remove(paths.CV_EXTRACT_OUTPUT_YAML)
        activity.log_event("job", name="cv_extract", event="harvest_failed",
                           level="error", reason="bad_yaml")
        state.update_state(job=dict(
            job, status="done", ok=False, harvested=True,
            harvest_error="Could not read the extracted data: {}".format(exc),
        ))
        return

    os.remove(paths.CV_EXTRACT_OUTPUT_YAML)
    activity.log_event(
        "job", name="cv_extract", event="draft_stored",
        fields=sum(1 for v in draft.values() if v),
    )
    state.update_state(
        profile_draft=draft,
        profile_draft_source=job.get("source_filename") or "your CV",
        job=dict(job, harvested=True),
    )


def _harvest_cv_import_if_ready():
    """CV-001 Phase B, called at the top of every GET /profile: resolves a finished
    cv_import job ONCE — the persisted job's own "harvested" flag guards against
    re-harvesting, so a reload never re-runs (or loses) a finished read. On success it
    writes the AI's CV data as the PDF's <stem>.cv.json sidecar (the next Update then
    opens the editor straight away, no second AI call) AND as a new draft, and returns
    the draft's id for the caller to redirect into the editor. A job that failed to
    run, or one whose reply wasn't usable JSON (caught by the worker thread), is a
    clear failure on the job record — the panel's red line carries the plain sentence,
    the raw reply stays in the job log — and never a sidecar or a draft. Returns None
    when there is nothing to harvest (no job / running / already harvested / failed)."""
    jobs.status()  # resolve running -> done/timeout as a side effect, same as any other poll
    job = jobs.current_job()
    if not job or job.get("name") != "cv_import" or job.get("status") == "running":
        return None
    if job.get("harvested"):
        return None

    def fail(message, reason):
        activity.log_event("job", name="cv_import", event="harvest_failed",
                           level="error", reason=_log_reason(reason))
        state.update_state(job=dict(job, status="done", ok=False, harvested=True,
                                    harvest_error=message))
        return None

    if not job.get("ok") or not os.path.isfile(paths.CV_IMPORT_OUTPUT_JSON):
        tail = jobs.read_log_full(job.get("log_path")) or ""
        last_line = next((ln.strip() for ln in reversed(tail.splitlines()) if ln.strip()), "")
        reason = last_line or "the import job did not produce an answer."
        # ERRORS-001: ONE plain sentence on the job; the raw text stays in the job's
        # own log, under the panel's Details.
        friendly_reason = friendly.friendly_profile_error(
            reason, provider=jobs._ai_badge_name(job.get("brain")))
        return fail(friendly_reason["message"],
                    "no_output" if not last_line else "failed_line")

    try:
        with open(paths.CV_IMPORT_OUTPUT_JSON, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        try:
            os.remove(paths.CV_IMPORT_OUTPUT_JSON)
        except OSError:
            pass
        return fail("The AI's answer could not be used. Try again.", "bad_json")
    try:
        os.remove(paths.CV_IMPORT_OUTPUT_JSON)
    except OSError:
        pass

    filename = job.get("source_filename") or ""
    stem = filename[:-4] if filename.lower().endswith(".pdf") else filename
    # Owner round 2026-12-12: the read's own seconds ride on the draft meta
    # ("Z.ai read your CV in N s" — shown ONCE on the editor's first render,
    # then popped). The SIDECAR is written timing-free: a later Update copies
    # the sidecar into a fresh draft and must never re-show the line.
    data = cv_data.set_import_meta(data, stem, filename,
                                   read_seconds=_job_seconds(job))
    draft_id = cv_data.save_draft(data)
    cv_data.save_cv_json(filename, cv_data.pop_read_seconds(data))
    activity.log_event("job", name="cv_import", event="imported",
                       filename=filename, draft=draft_id)
    state.update_state(job=dict(job, harvested=True))
    # CVSYNC-001: an import that read THE profile's own CV also offers the
    # profile sync. The flash survives the editor redirect (profile_page pops
    # it only on the non-redirect path), so the modal appears when the user
    # comes back to the CVs tab.
    sidecar = cv_data.load_cv_json(filename)
    if sidecar is not None:
        payload = _cv_sync_prompt_payload(filename, sidecar)
        if payload:
            pending = _FLASH.get("cvs") or {}
            pending["cv_sync"] = payload
            flash("cvs", **pending)
    return draft_id


def _job_seconds(job):
    """The job's own wall-clock seconds (ended - started) as a whole number,
    or None when either stamp is missing or the span is under a second —
    never a fabricated number, and the APP_TEST canned jobs (which finish in
    the same instant they start) stay timing-free."""
    started = job.get("started_at")
    ended = job.get("ended_at")
    if (isinstance(started, (int, float)) and not isinstance(started, bool)
            and isinstance(ended, (int, float)) and not isinstance(ended, bool)
            and ended > started):
        return int(ended - started)
    return None


def _saved_ai_badge():
    """The ONE saved AI as an _ai_badge dict ({name, logo, logo_class}), or None when
    nothing usable is saved. THE saved application brain decides (ONEAI-001): the
    Profile pages only ever SHOW it ("Reads with Z.ai") — no picker, no model field
    (PAGES-001 2.2, owner answer 3: the model is chosen on Connections, nowhere else)."""
    brain_id, _model, _option = llm.application_brain()
    return _ai_badge(brain_id) if brain_id else None


def cvs_context(banner=None, cv_sync_prompt=None):
    """The CVs tab (THE group landing, GET /profile): the CV pool as a row-list —
    title = file name without folder/.pdf, the default marked "Default", per-row
    Set as default + rename (pencil / double-click) + remove — or, with no CV
    yet, the two choices (upload, create). Every pool CV appears in the
    "Pick a CV to update" select: a CV with a .cv.json sidecar (editable) opens
    the editor directly; an uploaded PDF (no sidecar yet) is read into data by
    THE saved AI (cv_import, CV-001 Phase B) — the card names it ("Reads with
    <provider>", the ONE _ai_badge mapping), or shows the plain connect line
    when no AI is saved. job_status drives the shared job panel for the read
    and, since CVSYNC-001, the profile sync. cv_sync_prompt is the counted
    saves' pop-up payload (a flash — rendered once, then gone)."""
    ctx = base_context("profile")
    ctx["subtab"] = "cvs"
    ctx["cv_sync_prompt"] = cv_sync_prompt
    profile = profile_io.load_profile()
    default_resume = ((profile or {}).get("resume_file") or "").strip()
    ctx["default_resume"] = default_resume
    pool = state.cv_pdfs()
    ctx["cvs"] = [
        {"filename": pdf,
         "title": pdf[:-4] if pdf.lower().endswith(".pdf") else pdf,
         "is_default": default_resume == "data/{}".format(pdf),
         "editable": os.path.isfile(cv_data.sidecar_path(pdf))}
        for pdf in pool
    ]
    ctx["editable_cvs"] = [
        {"filename": cv["filename"], "title": cv["title"]}
        for cv in ctx["cvs"]
        if cv["editable"]
    ]
    ctx["ai_badge"] = _saved_ai_badge()
    ctx["job_status"] = jobs.status()
    # Owner round 2026-12-12: the preview column shows the SELECTED CV's PDF —
    # the first pool CV is selected by default (the row's click moves both).
    ctx["preview_name"] = pool[0] if pool else ""
    ctx["banner"] = banner
    ctx["stop_banner"] = None
    return ctx


def profile_context(form, errors, render_result, saved, cv_extract_banner=None, cv_selected=None,
                    stop_banner=None):
    # PAGES-001 step 4: this is the About you tab (GET/POST /profile/about). The
    # sidebar highlights "Profile" (active) for the whole group; the tab row shows
    # which tab you are on (subtab).
    ctx = base_context("profile")
    ctx["subtab"] = "about"
    ctx["form"] = form
    ctx["errors"] = errors
    ctx["render_result"] = render_result
    ctx["saved"] = saved
    st = state.load_state()
    ctx["edit_mode"] = profile_io.load_profile() is not None
    ctx["profile_draft"] = st.get("profile_draft")
    ctx["profile_draft_source"] = st.get("profile_draft_source") or ""
    ctx["ai_badge"] = _saved_ai_badge()
    ctx["job_status"] = jobs.status()
    ctx["cv_extract_banner"] = cv_extract_banner
    ctx["stop_banner"] = stop_banner
    ctx["experience_level_choices"] = profile_io.EXPERIENCE_LEVELS
    if not ctx["edit_mode"] and not form.get("posting_languages") and not errors:
        form["posting_languages"] = ["en"]  # searches are English for now
    ctx["cv_pool"] = state.cv_pdfs()
    ctx["cv_selected"] = cv_selected or (ctx["cv_pool"][-1] if ctx["cv_pool"] else None)
    # LANG-001: the "Job languages" checkboxes + any saved code the checkbox list
    # doesn't know (a hand-edited profile) — those render as ticked extra rows with
    # their code, so a save never silently drops them.
    ctx["posting_language_choices"] = profile_io.POSTING_LANGUAGE_CHOICES
    known_langs = {code for code, _name in profile_io.POSTING_LANGUAGE_CHOICES}
    lang_extras = []
    for code in (form.get("posting_languages") or []):
        code = str(code)
        if code.strip().lower() not in known_langs and code not in lang_extras:
            lang_extras.append(code)
    ctx["posting_language_extras"] = lang_extras
    return ctx


@app.get("/profile")
async def profile_page(request: Request):
    """PAGES-001 2.1: the Profile GROUP's landing IS the CVs tab — Profile opens on
    CVs (the sidebar's Profile link lands here, as does Home's readiness step).
    CV-001 Phase B: a finished cv_import read harvests here ONCE (the job's own
    "harvested" flag — a reload never re-runs it) and sends the user straight
    into the editor on its new draft; the layout poller's end-of-job reload is
    the GET that usually does it. CVSYNC-001: a finished cv_sync job harvests
    here too — the validated proposals land on the review page; the counted
    saves' pop-up rides the flash below."""
    jobs.poll_api_jobs()
    draft_id = _harvest_cv_import_if_ready()
    if draft_id:
        return RedirectResponse(
            url=url_path("profile_cv_edit") + "?draft=" + draft_id, status_code=303)
    if _harvest_cv_sync_if_ready():
        return RedirectResponse(url=url_path("profile_cv_sync_page"), status_code=303)
    flashed = flash_pop("cvs")
    return render(request, "cvs.html", cvs_context(
        banner=flashed.get("cv_banner"),
        cv_sync_prompt=flashed.get("cv_sync")))


@app.get("/profile/cvs")
async def cvs_page(request: Request):
    """The CVs tab's pre-2026-12-10 URL. The landing moved to GET /profile, so this
    old address redirects — every pre-step-4 URL keeps working."""
    return RedirectResponse(url=url_path("profile_page"), status_code=303)


@app.get("/profile/about")
async def profile_about_page(request: Request):
    """The About you tab (the old /profile page, moved per PAGES-001 2.2 so the group
    can open on CVs)."""
    jobs.poll_api_jobs()
    _harvest_cv_extract_if_ready()
    flashed = flash_pop("about")
    # A save that failed validation re-renders straight from the POST (the typed values
    # must survive); everything else arrives here by redirect with its message flashed.
    return render(request, "profile.html", profile_context(
        _profile_form_with_draft(), [],
        flashed.get("render_result"), bool(flashed.get("saved")),
        cv_extract_banner=flashed.get("cv_extract_banner"),
        cv_selected=flashed.get("cv_selected"),
        stop_banner=flashed.get("stop_banner"),
    ))


async def _profile_save_impl(request: Request):
    form = await request.form()
    errors = profile_io.validate(form)
    existing = profile_io.load_profile()
    attempted = profile_io.build_profile(form, existing=existing, cv_pool=state.cv_pdfs())

    if errors:
        activity.log_event("action", name="profile_save", ok=False,
                           validation_errors=len(errors), reason="validation")
        prefill = profile_io.form_from_profile(attempted)
        return render(request, "profile.html", profile_context(prefill, errors, None, False))

    profile_io.save_profile_yaml(attempted)
    render_result = actions.render_profile()
    activity.log_event("action", name="profile_save", ok=bool(render_result["ok"]),
                       reason=None if render_result.get("ok") else
                       _log_reason(render_result.get("details") or render_result.get("message")))
    # Nothing is stored to the profile until a save succeeds — this is that moment, so any
    # pending pre-fill draft has now either been accepted (copied into the saved fields
    # the human just submitted) or deliberately left out; either way it's stale now.
    state.update_state(profile_draft=None, profile_draft_source="")
    flash("about", render_result=render_result, saved=render_result["ok"])
    return redirect("about")


@app.post("/profile/about")
async def profile_save(request: Request):
    """The About you form's own URL (PAGES-001 step 4 moved it here so the group can
    open on CVs)."""
    return await _profile_save_impl(request)


@app.post("/profile")
async def profile_save_compat(request: Request):
    """The pre-step-4 form URL: a tab left open across the move still posts here —
    same save, same flash, old URLs keep working."""
    return await _profile_save_impl(request)


def _profile_form_with_draft():
    form_data = profile_io.form_from_profile(profile_io.load_profile())
    return profile_io.merge_profile_draft(form_data, state.load_state().get("profile_draft"))


@app.post("/profile/cv-upload")
async def profile_cv_upload(request: Request):
    """The CVs tab's upload row — the ONE upload form of the Profile group (PAGES-001
    2.1; the old per-page uploads on About you/Background moved here with the pool).
    Starting a fill is a separate, deliberate button on About you/Background."""
    form = await request.form()
    upload = await _save_cv_upload(form.get("cv_pdf"))
    activity.log_event("action", name="cv_upload", ok=upload["ok"],
                       reason=None if upload["ok"] else _log_reason(upload.get("message")))
    banner = {"ok": upload["ok"], "message": upload["message"]}
    selected = os.path.basename(upload["path"]) if upload.get("path") else None
    flash("cvs", cv_banner=banner, cv_selected=selected)
    return redirect("profile")


@app.post("/profile/cv-prefill")
async def profile_cv_prefill(request: Request):
    """About you's "Fill from my CV": starts the cv_extract text job with THE saved AI
    (jobs.start_cv_extract_job — ONEAI-001 step 2; the page named the provider, it
    never picked one, so the brain/model form fields are gone)."""
    form = await request.form()
    name = (form.get("cv_filename") or "").strip()
    # basename only, and only a PDF that really sits in the pool — the filename comes
    # from a <select> in the happy path, but a hand-crafted POST must not reach outside
    # the CV pool.
    bad_name = not name or "/" in name or "\\" in name or ".." in name or not name.lower().endswith(".pdf")
    pdf_path = None if bad_name else os.path.join(paths.CV_DATA_DIR, name)

    if bad_name or not os.path.isfile(pdf_path):
        activity.log_event("action", name="cv_prefill", ok=False,
                           reason="invalid or missing filename")
        banner = {"ok": False, "message": "Pick one of the CVs in the list."}
    else:
        ok, err = jobs.start_cv_extract_job(pdf_path)
        activity.log_event("action", name="cv_prefill", ok=ok,
                           reason=None if ok else _log_reason(err))
        # No "started" banner on success — the job panel itself is the feedback.
        banner = {"ok": False, "message": err} if err else None

    flash("about", cv_extract_banner=banner, cv_selected=name or None)
    return redirect("about")


async def _start_cv_import_and_back(filename):
    """The ONE cv_import starter behind both POSTs (the CVs tab's JS form posts
    /profile/cv/import directly; a no-JS Update lands on /profile/cv/new, which
    delegates here for a sidecar-less CV). Start refusals — no AI saved, another
    job running, a scanned PDF — come back as the plain ERRORS-001 sentence
    flashed on the CVs tab; on success there is no banner: the job panel on the
    page is the feedback ("Reading <title> with <provider>")."""
    ok, err = jobs.start_cv_import_job(os.path.join(paths.CV_DATA_DIR, filename))
    activity.log_event("action", name="cv_import", ok=ok,
                       filename=filename,
                       reason=None if ok else _log_reason(err))
    if err:
        flash("cvs", cv_banner={"ok": False, "message": err})
    return redirect("profile")


@app.post("/profile/cv/import")
async def profile_cv_import(request: Request):
    """CV-001 Phase B: "Update" on an UPLOADED PDF (a pool CV with no .cv.json
    sidecar yet). Starts the cv_import text job with THE saved AI — the app
    reads the PDF's text locally, the AI turns it into CV data, and the harvest
    (top of GET /profile) writes sidecar + draft and opens the editor. The PDF
    itself is never edited."""
    form = await request.form()
    # The CVs tab's <select> is named "source" (shared with /profile/cv/new); a
    # hand-made POST may say "filename" — both mean the pool file (owner bug
    # 2026-12-11: reading only "filename" refused every real click).
    filename = (form.get("source") or form.get("filename") or "").strip()
    # Pool membership only — the filename comes from a <select> in the happy
    # path, but a hand-crafted POST must not reach outside the CV pool.
    if filename not in state.cv_pdfs():
        activity.log_event("action", name="cv_import", ok=False,
                           reason="invalid or missing filename")
        flash("cvs", cv_banner={"ok": False, "message": "Pick one of the CVs in the list."})
        return redirect("profile")
    if os.path.isfile(cv_data.sidecar_path(filename)):
        # It already has data — re-reading it would spend an AI call to overwrite
        # the editable copy the Update button opens directly.
        flash("cvs", cv_banner={"ok": False, "message":
              "That CV already has editable data — Update opens it directly."})
        return redirect("profile")
    return await _start_cv_import_and_back(filename)


@app.post("/profile/cv/remove")
async def profile_cv_remove(request: Request):
    """The CVs tab's per-row remove. Deleting the file the profile points at would
    leave the run without a resume, so a removed default is replaced by the next CV
    in the pool (profile_io.default_resume_path — the same fallback the save uses);
    search queries that named the removed file follow the new default."""
    form = await request.form()
    filename = (form.get("filename") or "").strip()
    if filename not in state.cv_pdfs():
        flash("cvs", cv_banner={"ok": False, "message": "That file isn't in the CV pool anymore — refresh and try again."})
        return redirect("profile")

    os.remove(os.path.join(paths.CV_DATA_DIR, filename))
    # CV-001: a CV created or saved here carries a `<stem>.cv.json` sidecar — it
    # goes with the PDF, or a later upload of the same name would inherit the
    # old CV's editable data.
    sidecar = cv_data.sidecar_path(filename)
    if os.path.isfile(sidecar):
        try:
            os.remove(sidecar)
        except OSError:
            pass
    profile = profile_io.load_profile()
    if profile is not None and (profile.get("resume_file") or "").strip() == "data/{}".format(filename):
        remaining = state.cv_pdfs()
        new_default = profile_io.default_resume_path(existing=profile, cv_pool=remaining)
        profile["resume_file"] = new_default
        for q in (profile.get("job_search") or {}).get("search_queries") or []:
            if (q.get("resume") or "").strip() == "data/{}".format(filename):
                q["resume"] = new_default
        profile_io.save_profile_yaml(profile)
    activity.log_event("action", name="cv_remove", ok=True, filename=filename)
    flash("cvs", cv_banner={"ok": True, "message": "Removed {}.".format(filename)})
    return redirect("profile")


# ------------------------------------------------------------------------------
# CV EDITOR — CV-001 Phase A (owner decision 2026-12-11): the CV is DATA (a
# JSON Resume subset in `<stem>.cv.json`), the PDF is a printout. The editor
# (GET /profile/cv/edit) shows the form left and the live preview right; its
# one form autosaves to /profile/cv/draft (JS, debounced; a plain "Save draft"
# submit works without JS) and "Save as PDF" posts the SAME fields to
# /profile/cv/save — the PDF is always made from exactly what's on screen.
# Saving NEVER overwrites: updating `<stem>.pdf` writes `<stem> v2.pdf` (and so
# on); the sidecar JSON is written next to it and the draft is deleted. The
# render runs through headless Chrome OFF the event loop (asyncio.to_thread —
# DEADLOCK-001), and the ONE save slot is claimed NON-BLOCKING: a second save
# while one runs is refused at once, never waited on. Renaming a CV (pencil /
# double-click on the CVs tab) renames the PDF, its sidecar, and every
# profile.yaml reference to it; removing a CV deletes its sidecar too.
# ------------------------------------------------------------------------------

_DRAFT_GONE_MESSAGE = "That CV draft is gone — it may already have been saved or deleted."
_CV_SAVE_BUSY_MESSAGE = "A CV is already being saved — wait a moment."
_CV_SAVE_LOCK = threading.Lock()


def _cv_save_try_begin():
    """Non-blocking claim of the ONE save slot (True = claimed — release in a
    finally). False = a save is already running; the caller refuses at once and
    saves nothing. NEVER wait for this lock on the event-loop thread — acquire()
    there freezes the whole server (DEADLOCK-001); the render itself runs in a
    worker thread (asyncio.to_thread)."""
    return _CV_SAVE_LOCK.acquire(blocking=False)


def _cv_sync_prompt_payload(filename, data, kept=None):
    """CVSYNC-001 (owner approved 2026-12-13): the pop-up payload after a
    counted save — the just-saved CV is the profile's OWN CV (exact file name
    or version family: 'Ana_CV v2.pdf' updating 'Ana_CV.pdf' counts, since
    saving never overwrites) and it is not a tailored one-job CV
    (cv_sync.should_prompt carries the whole rule). `kept` is the draft the
    save came from — its stored meta counts too, so a draft born tailored
    (the later CV-002 tailor flow) stays tailored through every editor save
    even before the form itself carries the flag. Any other pool CV never
    asks. The payload rides the usual flash to the CVs tab, which renders it
    as the modal."""
    if cv_sync.is_tailored(kept):
        return None
    profile = profile_io.load_profile()
    if not profile or not cv_sync.should_prompt(data, filename, profile):
        return None
    stem = filename[:-4] if filename.lower().endswith(".pdf") else filename
    return {"filename": filename, "title": cv_data.title_of(data) or stem}


@app.get("/profile/cv/edit")
async def profile_cv_edit(request: Request):
    """The editor page. `?draft=<id>` names the draft being edited (created by
    POST /profile/cv/new); a bad or expired id lands back on the CVs tab with a
    plain sentence — never an error page."""
    draft_id = (request.query_params.get("draft") or "").strip()
    data = cv_data.load_draft(draft_id)
    if data is None:
        flash("cvs", cv_banner={"ok": False, "message": _DRAFT_GONE_MESSAGE})
        return redirect("profile")
    return await _render_cv_editor(request, draft_id)


async def _render_cv_editor(request: Request, draft_id, ask_error=None):
    """The editor's one render — GET /profile/cv/edit and the ask route's PRG
    back (an empty instruction or a refused start shows its sentence in the ask
    card, next to the button that caused it — TL-040's follow-up rule). The
    ask card's state is server-rendered truth: a pending suggestion renders the
    review, a running cv_change job for THIS draft renders the waiting line
    (the page's JS polls the status endpoint and reloads when it resolves)."""
    data = cv_data.load_draft(draft_id)
    if data is None:
        flash("cvs", cv_banner={"ok": False, "message": _DRAFT_GONE_MESSAGE})
        return redirect("profile")
    _harvest_cv_change_if_ready(draft_id)
    html = cv_render.render_html(data)
    # The page-count note is a REAL count (a throwaway Chrome print), computed
    # off the event loop; None (no Chrome / failed render) just hides the note.
    pages = await asyncio.to_thread(cv_render.count_pages_for_html, html)
    # CV-001 Phase B: a draft born from an import carries its provenance — the
    # editor says where the data came from and the form carries it back on every
    # save, so the line (and the meta) survive reloads.
    meta_job = (data.get("meta") or {}).get("jobapply") or {}
    # CV-001 Phase C: the ask card's state — a stored suggestion (review / error
    # / zero changes), else a running ask for this draft (waiting), else idle.
    suggestion = cv_data.load_suggestion(draft_id)
    ask_state = "idle"
    job = state.load_state().get("job") or {}
    if suggestion:
        if suggestion.get("ok") and not suggestion.get("changes"):
            ask_state = "nochange"
        elif suggestion.get("ok"):
            ask_state = "review"
        else:
            ask_state = "error"
    elif (job.get("name") == "cv_change" and job.get("status") == "running"
            and (job.get("draft_id") or "") == draft_id):
        ask_state = "waiting"
    # Owner round 2026-12-12: the waiting card carries the job's REAL start
    # (epoch seconds) — the "Asking <provider>… N s" counter computes from this
    # timestamp (a reload keeps the right number; a hidden tab throttles
    # timers, so the value is derived from the stamp, never by counting ticks).
    ask_started_at = job.get("started_at") if ask_state == "waiting" else None
    # An import's read time shows ONCE: pop it from the draft right here (and
    # re-save) so this first render is the only one that shows the line — a
    # reload, a Save or a later visit from the CVs tab finds no timing left.
    import_seconds = meta_job.get("read_seconds")
    if import_seconds:
        try:
            cv_data.save_draft(
                cv_data.pop_read_seconds(data), draft_id=draft_id)
        except (OSError, ValueError):
            pass
    ctx = base_context("profile")
    ctx["subtab"] = "cvs"
    ctx["draft_id"] = draft_id
    ctx["v"] = cv_data.form_values_from_data(data)
    ctx["title"] = cv_data.title_of(data) or cv_data.default_title(data)
    ctx["imported_source"] = meta_job.get("source") if meta_job.get("imported") else ""
    ctx["import_seconds"] = import_seconds
    # CVSYNC-001: the tailored guard flag rides the form back on every save.
    ctx["cv_tailored"] = 1 if meta_job.get("tailored_for_job") else None
    ctx["ai_badge"] = _saved_ai_badge()
    ctx["pages"] = pages
    ctx["stop_banner"] = None
    ctx["ask_state"] = ask_state
    ctx["suggestion"] = suggestion
    ctx["ask_error"] = ask_error
    ctx["ask_provider"] = (jobs._ai_badge_name(job.get("brain")) if ask_state == "waiting"
                           else (_saved_ai_badge() or {}).get("name", "the AI"))
    ctx["ask_started_at"] = ask_started_at
    return render(request, "cv_edit.html", ctx)


@app.post("/profile/cv/new")
async def profile_cv_new(request: Request):
    """Starts a draft: with `source` = a pool PDF that has a .cv.json sidecar,
    the editor opens on a fresh draft COPY of it (the saved CV stays untouched);
    without one, on a BLANK slate (owner 2026-12-11): every basics field empty,
    one starter entry in work/education/skills/languages — the preview shows
    grey placeholders, typing replaces them, nothing is saved until Save.
    (cv_data.new_from_profile() stays for a later "Fill from About you".)
    Both land in the editor."""
    form = await request.form()
    source = (form.get("source") or "").strip()
    if source:
        if source not in state.cv_pdfs():
            flash("cvs", cv_banner={"ok": False, "message": "Pick one of the CVs in the list."})
            return redirect("profile")
        data = cv_data.load_cv_json(source)
        if data is None:
            # CV-001 Phase B: an uploaded PDF has no sidecar — "Update" reads it
            # into data with the saved AI (the same starter the JS form posts to
            # /profile/cv/import directly; the no-JS path just lands here).
            return await _start_cv_import_and_back(source)
        # The draft takes the SOURCE CV's name (task CV-001): updating
        # `Ana_CV v2.pdf` saves as `Ana_CV v3.pdf`, a first update of
        # `Ana_CV.pdf` as `Ana_CV v2.pdf`.
        default_name = source[:-4] if source.lower().endswith(".pdf") else source
        cv_data.set_title(data, default_name)
    else:
        data = cv_data.blank()
        if not cv_data.title_of(data):
            cv_data.set_title(data, cv_data.default_title(data))
    draft_id = cv_data.save_draft(data)
    activity.log_event("action", name="cv_new", ok=True, from_source=bool(source))
    return RedirectResponse(
        url=url_path("profile_cv_edit") + "?draft=" + draft_id, status_code=303)


@app.post("/profile/cv/draft")
async def profile_cv_draft_save(request: Request):
    """Autosave (JS fetch → JSON, with the fresh page count for the note) and
    the no-JS "Save draft" submit (→ back into the editor, PRG) — both post the
    same form fields; the draft is re-validated every time."""
    form = await request.form()
    draft_id = (form.get("draft") or "").strip()
    current = cv_data.load_draft(draft_id)
    if current is None:
        # The fetch follows this redirect too; its JS sees non-JSON and reloads.
        flash("cvs", cv_banner={"ok": False, "message": _DRAFT_GONE_MESSAGE})
        return redirect("profile")
    data = cv_data.data_from_form(form)
    # A no-JS "Save draft" posts no cv_title (the JS fill is the only writer of
    # that field) — the draft's own title must survive that, not reset to the
    # default.
    if not cv_data.title_of(data):
        cv_data.set_title(data, cv_data.title_of(current) or cv_data.default_title(data))
    cv_data.save_draft(data, draft_id=draft_id)
    pages = await asyncio.to_thread(
        cv_render.count_pages_for_html, cv_render.render_html(data))
    activity.log_event("action", name="cv_draft_save", ok=True)
    if (form.get("via") or "").strip() == "js":
        return JSONResponse({"ok": True, "pages": pages})
    return RedirectResponse(
        url=url_path("profile_cv_edit") + "?draft=" + draft_id, status_code=303)


# The preview iframe's own tiny "gone" page (a bad draft id inside the iframe
# must not redirect the whole app; it says the plain sentence, nothing else).
_PREVIEW_GONE_PAGE = (
    "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<title>CV preview</title></head><body>"
    "<p style=\"font-family:sans-serif;color:#555;padding:16px\">"
    "This preview is gone — the draft was saved or removed.</p></body></html>"
)


@app.get("/profile/cv/preview")
async def profile_cv_preview(request: Request):
    """The live preview's first load: the draft rendered as the house-style HTML
    WITH the grey placeholders (preview=True — pure HTML, no Chrome; the
    page-count note's Chrome print happens on the editor/draft routes, not
    here, so a refresh is instant)."""
    draft_id = (request.query_params.get("draft") or "").strip()
    data = cv_data.load_draft(draft_id)
    if data is None:
        return HTMLResponse(_PREVIEW_GONE_PAGE, status_code=404)
    return HTMLResponse(cv_render.render_html(data, preview=True))


@app.post("/profile/cv/preview-live")
async def profile_cv_preview_live(request: Request):
    """The editor's LIVE preview (owner 2026-12-11): the posted editor form (the
    same fields as the autosave) rendered straight to house HTML with the
    placeholders — the JS swaps it into the iframe without a reload, so typing
    shows on the paper at once. Writes NOTHING: no draft, no pool file — the
    draft is saved only by /profile/cv/draft. The session gate
    (require_session middleware) covers it like every profile route."""
    form = await request.form()
    data = cv_data.data_from_form(form)
    return HTMLResponse(cv_render.render_html(data, preview=True))


@app.get("/profile/cv/file")
async def profile_cv_file(request: Request):
    """Owner round 2026-12-12: the CVs tab's preview column — the SELECTED CV's
    PDF, read-only, shown inline (the browser's own PDF viewer). ONLY files the
    pool listing names are served: the `name` parameter must be an exact member
    of state.cv_pdfs(), so `../`, absolute paths, url-encoded tricks and any
    name outside the pool are refused with a plain 404 — there is no path to
    traverse (the file is opened as the pool-listed basename only). No
    Content-Disposition is set, so the browser shows it, never downloads."""
    name = (request.query_params.get("name") or "").strip()
    if name not in state.cv_pdfs():
        return PlainTextResponse("That file isn't in the CV pool.", status_code=404)
    return FileResponse(os.path.join(paths.CV_DATA_DIR, name), media_type="application/pdf")


# ------------------------------------------------------------------------------
# ASK THE AI TO CHANGE SOMETHING — CV-001 Phase C (owner said "phase C",
# 2026-12-11). The editor's ask card: the user types ONE instruction, the ask
# first autosaves the draft (JS — the AI must see exactly what is on screen),
# then ONE cv_change text job turns draft + instruction into a full updated CV.
# The APP diffs old vs new (cv_data.diff — the AI never supplies a change list)
# and stores the changes as the draft's suggestion; the card shows them as an
# accept/reject list. Apply merges ONLY the checked changes into the draft
# (cv_data.apply_changes) and the editor reloads on the new data; Discard
# clears the suggestion. The suggestion survives reloads (it lives next to the
# draft); a new Ask replaces it. All errors are the plain ERRORS-001 sentences
# in the ask card, next to the button — never raw text on the page.
# ------------------------------------------------------------------------------


def _harvest_cv_change_if_ready(draft_id):
    """Consumes ONE finished cv_change job for `draft_id` (the job's own
    `harvested` flag — a poll or a reload never re-runs it, the cv_import
    lesson): reads the output file the thread validated, diffs it against the
    CURRENT draft (the form is locked while the job runs, so this is what the
    AI saw) and stores the result as the draft's suggestion — the changes plus
    the AI's note, or the plain error sentence for a failed/unusable reply.
    Runs on the server thread (the editor GET and the status poll), so the
    state write is the usual safe one. Deletes the output file either way."""
    job = state.load_state().get("job") or {}
    if job.get("name") != "cv_change" or job.get("harvested"):
        return
    if (job.get("draft_id") or "") != draft_id:
        return
    if job.get("status") == "running":
        return
    if job.get("status") == "done" and job.get("ok"):
        payload = None
        try:
            with open(paths.CV_CHANGE_OUTPUT_JSON, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            payload = None
        new_cv = payload.get("cv") if isinstance(payload, dict) else None
        if isinstance(new_cv, dict) and new_cv:
            old = cv_data.load_draft(draft_id) or {}
            # Owner round 2026-12-12: the ask's own seconds ride WITH the
            # suggestion — the review's quiet "Z.ai answered in N s" line
            # survives reloads (the suggestion file is the review's storage).
            cv_data.save_suggestion(draft_id, {
                "ok": True,
                "note": str(payload.get("note") or ""),
                "seconds": _job_seconds(job),
                "changes": cv_data.diff(old, cv_data.validate(new_cv)),
                "new": cv_data.validate(new_cv),
            })
        else:
            cv_data.save_suggestion(draft_id, {
                "ok": False,
                "error": "The AI's answer could not be used. Try again."})
    else:
        # failed / timeout / restarted: the plain sentence the status mapping
        # already produced (or the unusable-reply one for a missing output)
        error = job.get("harvest_error") or jobs._note_error_message(
            job.get("error") or "the AI's answer wasn't usable JSON", job.get("brain"))
        cv_data.save_suggestion(draft_id, {"ok": False, "error": error})
    state.update_state(job=dict(job, harvested=True))
    try:
        os.remove(paths.CV_CHANGE_OUTPUT_JSON)
    except OSError:
        pass


@app.post("/profile/cv/ai-change")
async def profile_cv_ai_change(request: Request):
    """Starts ONE cv_change job for the draft. The JS ask posts {draft,
    instruction} after its autosave; without JS the form posts the same two
    fields and the draft on disk is what the AI sees. An empty instruction is
    refused in plain words with the editor re-rendered (the sentence sits in
    the ask card, next to the button — TL-040's follow-up); a refused start
    (no AI, another job running) shows the same way. Success re-enters the
    editor (PRG), which renders the waiting card and starts the poll."""
    form = await request.form()
    draft_id = (form.get("draft") or "").strip()
    instruction = (form.get("instruction") or "").strip()
    if cv_data.load_draft(draft_id) is None:
        flash("cvs", cv_banner={"ok": False, "message": _DRAFT_GONE_MESSAGE})
        return redirect("profile")
    if not instruction:
        return await _render_cv_editor(
            request, draft_id,
            ask_error="Type what should change first.")
    ok, err = jobs.start_cv_change_job(draft_id, instruction)
    if not ok:
        activity.log_event("action", name="cv_ai_ask", ok=False, reason=_log_reason(err))
        # A refused ask because THIS draft's ask is already running renders the
        # waiting card — that IS the visible answer (the form is locked and the
        # poll continues); no banner on top of it.
        job = state.load_state().get("job") or {}
        busy_here = (job.get("name") == "cv_change" and job.get("status") == "running"
                     and (job.get("draft_id") or "") == draft_id)
        return await _render_cv_editor(
            request, draft_id, ask_error=None if busy_here else err)
    activity.log_event("action", name="cv_ai_ask", ok=True, draft=draft_id)
    return RedirectResponse(
        url=url_path("profile_cv_edit") + "?draft=" + draft_id, status_code=303)


@app.get("/profile/cv/ai-change/status")
async def profile_cv_ai_change_status(request: Request):
    """The ask card's small poll (JS, every 2 s while the waiting card shows):
    {"running": true} until THIS draft's cv_change job resolves — the harvest
    runs here first, so the reload that follows lands straight on the review.
    No full page is ever rendered for this route."""
    draft_id = (request.query_params.get("draft") or "").strip()
    # The editor's ONLY poll: it must collect a finished thread job itself (2026-12-12,
    # owner's ask waited forever — nothing else on this page calls jobs.status()).
    jobs.status()
    _harvest_cv_change_if_ready(draft_id)
    job = state.load_state().get("job") or {}
    running = (job.get("name") == "cv_change" and job.get("status") == "running"
               and (job.get("draft_id") or "") == draft_id)
    return JSONResponse({"running": bool(running)})


@app.post("/profile/cv/ai-change/apply")
async def profile_cv_ai_change_apply(request: Request):
    """Apply selected: the review's checkboxes (name="accept", one per change,
    values = the change ids the APP computed) merge into the draft through
    cv_data.apply_changes — the suggestion's stored `new` CV is the source, the
    CURRENT draft is the base (typed-but-unsaved edits keep waiting in the
    form; the disk draft is what the review was computed from). The suggestion
    is consumed; the editor reloads on the merged data, preview included."""
    form = await request.form()
    draft_id = (form.get("draft") or "").strip()
    suggestion = cv_data.load_suggestion(draft_id)
    current = cv_data.load_draft(draft_id)
    if not suggestion or not suggestion.get("ok") or current is None:
        flash("cvs", cv_banner={"ok": False, "message":
              "That suggestion is gone — ask again."})
        return redirect("profile")
    accepted = [str(v) for v in form.getlist("accept")]
    merged = cv_data.apply_changes(current, suggestion.get("new") or {}, accepted)
    cv_data.save_draft(merged, draft_id=draft_id)
    cv_data.delete_suggestion(draft_id)
    activity.log_event("action", name="cv_ai_apply", ok=True,
                       accepted=len(accepted), offered=len(suggestion.get("changes") or []))
    return RedirectResponse(
        url=url_path("profile_cv_edit") + "?draft=" + draft_id, status_code=303)


@app.post("/profile/cv/ai-change/discard")
async def profile_cv_ai_change_discard(request: Request):
    """Discard: clears the stored suggestion; the draft is untouched. The
    editor reloads with the idle ask card."""
    form = await request.form()
    draft_id = (form.get("draft") or "").strip()
    cv_data.delete_suggestion(draft_id)
    activity.log_event("action", name="cv_ai_discard", ok=True, draft=draft_id)
    return RedirectResponse(
        url=url_path("profile_cv_edit") + "?draft=" + draft_id, status_code=303)


@app.post("/profile/cv/save")
async def profile_cv_save(request: Request):
    """Save as PDF: renders what's on screen, writes the pool PDF + its sidecar
    .cv.json, deletes the draft. NEVER overwrites — a name already in the pool
    becomes the next version (`x.pdf` → `x v2.pdf`, `x v2.pdf` → `x v3.pdf`),
    and _unique_path guards any collision on top of that (same rule as
    uploads). One save at a time, non-blocking (DEADLOCK-001)."""
    form = await request.form()
    draft_id = (form.get("draft") or "").strip()
    data = cv_data.data_from_form(form)
    # CVSYNC-001: the draft's stored meta is read BEFORE the save deletes the
    # draft — a tailored flag rides the draft (the later tailor flow), and the
    # editor form does not carry it back yet.
    kept_draft = cv_data.load_draft(draft_id)
    # Title order: the bar's visible field (cv_title_field), then what rode in
    # as cv_title, then the draft's kept title, then "<Name> CV" — a no-JS
    # submit must not rename the CV to the default.
    title = (form.get("cv_title_field") or "").strip() or cv_data.title_of(data)
    if not title:
        kept = cv_data.load_draft(draft_id)
        title = cv_data.title_of(kept) if kept else ""
    if not title:
        title = cv_data.default_title(data)
    cv_data.set_title(data, title)
    # Version BEFORE sanitizing: the upload sanitizer would eat the " v2"
    # suffix's space ("Ana_CV v2" → "Ana_CV_v2"), so split it off first. A
    # name that itself carries vN continues the count; a name already in the
    # pool becomes v2; anything else keeps the typed name. _unique_path below
    # guards any remaining collision (same never-clobbers rule as uploads).
    base_title, past_version = cv_data.split_version_suffix(title)
    target = _sanitize_pdf_filename(base_title)
    # "Update" = the name being saved is a CV the pool already has (the plain
    # name, or one the user carried forward as " vN") — its save message then
    # points at the old version.
    updated = target in state.cv_pdfs() or bool(past_version)
    if past_version:
        stem = target[:-4] if target.lower().endswith(".pdf") else target
        target = "{} v{}.pdf".format(stem, past_version + 1)
    elif updated:
        target = cv_data.next_version_filename(target)

    if not _cv_save_try_begin():
        flash("cvs", cv_banner={"ok": False, "message": _CV_SAVE_BUSY_MESSAGE})
        return redirect("profile")
    try:
        os.makedirs(paths.CV_DATA_DIR, exist_ok=True)
        dest = _unique_path(paths.CV_DATA_DIR, target)
        dest_name = os.path.basename(dest)
        html = cv_render.render_html(data)
        try:
            await asyncio.to_thread(cv_render.render_pdf, html, dest)
        except cv_render.CvRenderError as exc:
            # ERRORS-001: one plain sentence, the raw Chrome log only under Details.
            activity.log_event("action", name="cv_save", ok=False,
                               reason="chrome_missing" if exc.chrome_missing else "render_failed")
            flash("cvs", cv_banner=friendly.friendly_cv_error(
                exc.raw, chrome_missing=exc.chrome_missing))
            return redirect("profile")
        cv_data.save_cv_json(dest_name, data)
        cv_data.delete_draft(draft_id)
    finally:
        _CV_SAVE_LOCK.release()

    stem = dest_name[:-4] if dest_name.lower().endswith(".pdf") else dest_name
    activity.log_event("action", name="cv_save", ok=True, filename=dest_name, updated=updated)
    # CVSYNC-001: a successful save of the profile's own CV (the editor's Save
    # as PDF — the destination of the Ask-the-AI flow too, which only edits
    # the draft) offers the profile sync as a modal on the CVs tab. The
    # draft's stored meta counts for the tailored guard (a draft born tailored
    # stays tailored — the form does not carry the flag yet). Not now and any
    # other CV simply never ask.
    sync_prompt = _cv_sync_prompt_payload(dest_name, data, kept=kept_draft)
    if updated:
        message = "{} saved. You can delete the old version in the list.".format(stem)
    else:
        message = "{} saved.".format(stem)
    flash("cvs", cv_banner={"ok": True, "message": message}, cv_sync=sync_prompt)
    return redirect("profile")


@app.post("/profile/cv/rename")
async def profile_cv_rename(request: Request):
    """The row's inline rename (pencil / double-click): renames the pool PDF,
    its `<stem>.cv.json` sidecar, and every profile.yaml reference — resume_file,
    job_search.search_queries[].resume and job_search.cv_by_title[].resume
    (exact `data/<old>` matches only). The new name is sanitized exactly like an
    upload (so path tricks collapse to a safe basename) and an existing name is
    refused. JSON — the page's fetch reloads the list on ok."""
    form = await request.form()
    filename = (form.get("filename") or "").strip()
    new_title = (form.get("new_title") or "").strip()

    def reply(ok, message=""):
        return JSONResponse({"ok": ok, "message": message})

    if filename not in state.cv_pdfs():
        return reply(False, "That file isn't in the CV pool anymore — refresh and try again.")
    safe = _sanitize_pdf_filename(new_title)
    if safe == filename:
        return reply(True)
    # macOS file systems ignore case: "cv.pdf" → "CV.pdf" is the same file, not a taken name.
    if safe.lower() != filename.lower() and os.path.exists(os.path.join(paths.CV_DATA_DIR, safe)):
        return reply(False, "A CV with that name already exists.")

    os.rename(os.path.join(paths.CV_DATA_DIR, filename),
              os.path.join(paths.CV_DATA_DIR, safe))
    old_sidecar = cv_data.sidecar_path(filename)
    if os.path.isfile(old_sidecar):
        os.rename(old_sidecar, cv_data.sidecar_path(safe))

    refs = 0
    profile = profile_io.load_profile()
    if profile is not None:
        if (profile.get("resume_file") or "").strip() == "data/{}".format(filename):
            profile["resume_file"] = "data/{}".format(safe)
            refs += 1
        job_search = profile.get("job_search") or {}
        for query in job_search.get("search_queries") or []:
            if (query.get("resume") or "").strip() == "data/{}".format(filename):
                query["resume"] = "data/{}".format(safe)
                refs += 1
        for entry in job_search.get("cv_by_title") or []:
            if (entry.get("resume") or "").strip() == "data/{}".format(filename):
                entry["resume"] = "data/{}".format(safe)
                refs += 1
        if refs:
            profile_io.save_profile_yaml(profile)

    activity.log_event("action", name="cv_rename", ok=True,
                       filename=filename, new_filename=safe, profile_refs=refs)
    return reply(True)


# ------------------------------------------------------------------------------
# SYNC PROFILE TO THE CV — CVSYNC-001 (owner pick 2026-12-13, Proposal-1):
# "a pop-up asks you [after you change your CV] to update your profile answers
# so they match, and the AI proposes changes". A COUNTED save (the editor's
# Save as PDF — also the Ask-the-AI flow's destination — and a cv_import read
# of the profile's own CV) flashes the modal onto the CVs tab; "Yes, show me"
# starts ONE cv_sync job (the saved AI compares the CV with the screened
# profile fields + qa_bank.md and returns proposals); the harvest stores the
# VALIDATED proposals (forbidden fields — salary, blocklist, search settings,
# contact data — and misquoted `old`s dropped by cv_sync.clean_proposals) for
# the review page, where each row is accepted or skipped and "Apply accepted"
# writes ONLY the accepted rows — profile fields through profile_io's writer
# (every other key, the per-search flags included, survives), the answer bank
# by exact-text replace. Both files are backed up (a dated
# `*.before-cvsync-<ts>` copy next to each) before the first write; a stale
# `old` fails that one row with a plain sentence and changes nothing else.
# Nothing is ever written without the user's accept.
# ------------------------------------------------------------------------------

_SYNC_APPLY_NONE_MESSAGE = "No updates were selected — nothing was changed."


def _load_sync_review():
    """The stored review (paths.CV_SYNC_PROPOSALS_JSON) with display labels —
    or None when there is none (consumed, discarded, never written)."""
    try:
        with open(paths.CV_SYNC_PROPOSALS_JSON, encoding="utf-8") as fh:
            review = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(review, dict) or not review.get("proposals"):
        return None
    for prop in review["proposals"]:
        if isinstance(prop, dict):
            prop["label"] = cv_sync.path_label(prop.get("where") or "")
    return review


def _harvest_cv_sync_if_ready():
    """Called at the top of GET /profile (next to the import harvest):
    resolves a finished cv_sync job ONCE (the job's own `harvested` flag).
    Success re-validates every proposal against the CURRENT profile and
    answer bank (cv_sync.clean_proposals — the forbidden-field law and the
    exact-`old` law are the APP's, never the AI's) and stores the kept rows
    as the review; the caller then redirects into the review page. Zero kept
    rows is a quiet success: the CVs tab gets one plain ok banner. A failed
    or unusable job lands on the job record as the plain ERRORS-001 sentence
    (the panel's red line; raw text stays in the log)."""
    job = state.load_state().get("job") or {}
    if job.get("name") != "cv_sync" or job.get("harvested"):
        return None
    if job.get("status") == "running":
        return None

    def fail(message, reason):
        activity.log_event("job", name="cv_sync", event="harvest_failed",
                           level="error", reason=_log_reason(reason))
        state.update_state(job=dict(job, status="done", ok=False, harvested=True,
                                    harvest_error=message))
        return None

    payload = None
    if job.get("ok") and os.path.isfile(paths.CV_SYNC_OUTPUT_JSON):
        try:
            with open(paths.CV_SYNC_OUTPUT_JSON, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            payload = None
    try:
        os.remove(paths.CV_SYNC_OUTPUT_JSON)
    except OSError:
        pass
    if not isinstance(payload, dict) or not isinstance(payload.get("proposals"), list):
        return fail("The AI's answer could not be used. Try again.",
                    "no_output" if not job.get("ok") else "bad_json")

    profile = profile_io.load_profile() or {}
    bank_text = None
    if os.path.isfile(paths.QA_BANK_MD):
        try:
            with open(paths.QA_BANK_MD, encoding="utf-8") as fh:
                bank_text = fh.read()
        except OSError:
            bank_text = None
    kept, dropped = cv_sync.clean_proposals(payload["proposals"], profile, bank_text)
    state.update_state(job=dict(job, harvested=True))
    activity.log_event("job", name="cv_sync", event="proposals_stored",
                       kept=len(kept), dropped=len(dropped))
    if not kept:
        flash("cvs", cv_banner={"ok": True, "message":
              "Your profile and answers already match your CV — nothing to update."})
        return None
    try:
        os.makedirs(os.path.dirname(paths.CV_SYNC_PROPOSALS_JSON), exist_ok=True)
        with open(paths.CV_SYNC_PROPOSALS_JSON, "w", encoding="utf-8") as fh:
            json.dump({
                "ok": True,
                "proposals": kept,
                "dropped": dropped,
                "cv_filename": job.get("cv_filename") or "",
                "brain": job.get("brain") or "",
                "seconds": _job_seconds(job),
            }, fh, ensure_ascii=False)
    except OSError:
        flash("cvs", cv_banner={"ok": False, "message":
              "The suggestions could not be stored. Try again."})
        return None
    return True


def _backup_before_cvsync(timestamp):
    """The dated pre-write copies (a `*.before-cvsync-<ts>` file NEXT TO each
    original — the LIVE-002 cleanup precedent): profile.yaml, qa_bank.md and
    the cv-builder answer bank mirror, each only when it exists. Called once
    per Apply batch, before the first write."""
    made = []
    for path in (paths.PROFILE_YAML, paths.QA_BANK_MD, paths.SKILL_ANSWER_BANK):
        if os.path.isfile(path):
            backup = "{}.before-cvsync-{}".format(path, timestamp)
            try:
                with open(path, "rb") as src, open(backup, "wb") as dst:
                    dst.write(src.read())
                made.append(os.path.basename(backup))
            except OSError:
                pass
    return made


@app.post("/profile/cv/sync/start")
async def profile_cv_sync_start(request: Request):
    """The modal's "Yes, show me": ONE cv_sync job over the CV named in the
    pop-up. Every guard re-checks the truth at POST time (pool membership, a
    saved sidecar, the profile still using the CV); refusals are the plain
    ERRORS-001 sentences on the CVs tab. Success shows no banner — the job
    panel below the CV list is the feedback, and the layout poller's
    end-of-job reload runs the harvest, which lands on the review page."""
    form = await request.form()
    filename = (form.get("filename") or "").strip()

    def back(message):
        flash("cvs", cv_banner={"ok": False, "message": message})
        return redirect("profile")

    data = cv_data.load_cv_json(filename)
    if data is None or filename not in state.cv_pdfs():
        return back("That CV isn't in the list anymore — refresh and try again.")
    profile = profile_io.load_profile()
    if not profile or not cv_sync.should_prompt(data, filename, profile):
        return back("Only the CV your profile uses can be synced.")
    ok, err = jobs.start_cv_sync_job(filename)
    if not ok:
        activity.log_event("action", name="cv_sync_start", ok=False,
                           reason=_log_reason(err))
        return back(err)
    activity.log_event("action", name="cv_sync_start", ok=True, filename=filename)
    return redirect("profile")


@app.post("/profile/cv/sync/dismiss")
async def profile_cv_sync_dismiss(request: Request):
    """The modal's "Not now": clears the pop-up, changes nothing."""
    activity.log_event("action", name="cv_sync_dismiss", ok=True)
    return redirect("profile")


@app.get("/profile/cv/sync")
async def profile_cv_sync_page(request: Request):
    """The review page: the validated proposals as a row-list — old → new plus
    why, a checkbox per row (ticked = accept, unticked = skip) and "Apply
    accepted". With no stored review it simply goes back to the CVs tab."""
    review = _load_sync_review()
    if review is None:
        return redirect("profile")
    flashed = flash_pop("sync")
    ctx = base_context("profile")
    ctx["subtab"] = "cvs"
    ctx["review"] = review
    ctx["banner"] = flashed.get("banner")
    ctx["ai_name"] = jobs._ai_badge_name(review.get("brain") or "")
    return render(request, "cv_sync.html", ctx)


@app.post("/profile/cv/sync/apply")
async def profile_cv_sync_apply(request: Request):
    """Apply accepted: profile rows go through profile_io's writer (load →
    mutate → save — every other key, the per-search flags included, stays);
    answer-bank rows are exact-text replaces of `old` in qa_bank.md (the
    cv-builder mirror is rewritten with the same text, exactly as the
    Background tab's Save keeps the two in step). The dated backups land
    before the FIRST write of the batch. A row whose `old` is no longer
    found exactly fails BY ITSELF with a plain sentence — the other rows
    still apply. Applied rows leave the review; failed rows stay on it (the
    page says why); when nothing remains the review is consumed."""
    review = _load_sync_review()
    if review is None:
        flash("cvs", cv_banner={"ok": False, "message":
              "That suggestion is gone — save your CV again to start a new sync."})
        return redirect("profile")
    form = await request.form()
    accepted = {str(v) for v in form.getlist("accept")}
    rows = [p for p in review.get("proposals") or [] if isinstance(p, dict)]
    to_apply = [p for p in rows if p.get("id") in accepted]

    applied, failed = 0, []
    outcomes = {}          # id -> None (applied) or the plain failure sentence
    if to_apply:
        profile = profile_io.load_profile() or {}
        bank_text = None
        if os.path.isfile(paths.QA_BANK_MD):
            try:
                with open(paths.QA_BANK_MD, encoding="utf-8") as fh:
                    bank_text = fh.read()
            except OSError:
                bank_text = None
        profile_changed = bank_changed = False
        for prop in to_apply:
            try:
                if prop.get("file") == "profile":
                    cv_sync.apply_profile_proposal(profile, prop)
                    profile_changed = True
                else:
                    if bank_text is None:
                        raise ValueError(cv_sync._DROP_NO_BANK)
                    bank_text = cv_sync.apply_bank_text(bank_text, prop)
                    bank_changed = True
                outcomes[prop.get("id")] = None
                applied += 1
            except ValueError as exc:
                outcomes[prop.get("id")] = str(exc)
                failed.append(prop)
        if profile_changed or bank_changed:
            _backup_before_cvsync(time.strftime("%Y%m%d-%H%M%S"))
        if profile_changed:
            profile_io.save_profile_yaml(profile)
        if bank_changed:
            os.makedirs(os.path.dirname(paths.QA_BANK_MD), exist_ok=True)
            with open(paths.QA_BANK_MD, "w", encoding="utf-8") as fh:
                fh.write(bank_text)
            os.makedirs(paths.SKILL_DIR, exist_ok=True)
            with open(paths.SKILL_ANSWER_BANK, "w", encoding="utf-8") as fh:
                fh.write(bank_text)

    # the rows that stay on the review: everything the user did not accept,
    # plus every accepted row that failed (with its plain sentence)
    remaining = []
    for prop in rows:
        if prop.get("id") in accepted:
            error = outcomes.get(prop.get("id"))
            if error:
                remaining.append(dict(prop, error=error))
        else:
            remaining.append(prop)

    activity.log_event("action", name="cv_sync_apply", ok=True,
                       applied=applied, failed=len(failed), offered=len(rows))
    if not to_apply:
        # nothing selected is a decision too: the review stays, nothing changed
        flash("sync", banner={"ok": False, "message": _SYNC_APPLY_NONE_MESSAGE})
        return redirect("profile_cv_sync_page")
    if failed:
        # only FAILED rows stay on the review (a skipped row is decided); the
        # page says which and why
        message = "{} update{} applied.".format(applied, "" if applied == 1 else "s")
        message += " {} could not be applied — the file changed since it was read.".format(
            len(failed))
        try:
            os.makedirs(os.path.dirname(paths.CV_SYNC_PROPOSALS_JSON), exist_ok=True)
            with open(paths.CV_SYNC_PROPOSALS_JSON, "w", encoding="utf-8") as fh:
                json.dump(dict(review, proposals=remaining), fh, ensure_ascii=False)
        except OSError:
            pass
        flash("sync", banner={"ok": bool(applied), "message": message})
        return redirect("profile_cv_sync_page")
    try:
        os.remove(paths.CV_SYNC_PROPOSALS_JSON)
    except OSError:
        pass
    message = "{} update{} applied. Your profile now matches your CV.".format(
        applied, "" if applied == 1 else "s")
    flash("cvs", cv_banner={"ok": True, "message": message})
    return redirect("profile")


@app.post("/profile/cv/sync/discard")
async def profile_cv_sync_discard(request: Request):
    """Discard: clears the stored proposals; the profile and the answer bank
    are untouched."""
    try:
        os.remove(paths.CV_SYNC_PROPOSALS_JSON)
    except OSError:
        pass
    activity.log_event("action", name="cv_sync_discard", ok=True)
    flash("cvs", cv_banner={"ok": True, "message":
          "Discarded — nothing was changed."})
    return redirect("profile")


# ------------------------------------------------------------------------------
# CONNECTIONS (PAGES-001 step 3 rework, owner design 2026-12-10) — three cards,
# top to bottom: "Job boards" (LinkedIn: open the agent Chrome, confirm logged in,
# a quiet "Check again" once connected), "Intelligence" (THE one AI for every part:
# four provider rows, EACH with ITS OWN status — Connected with API key / with your
# account, or Not connected; the radio = "use this one"; below it the model select;
# the selected provider's way to connect or, when connected, ONE "Connected with …"
# line + Edit) and "AI usage" (last day / week / month, totalled by SQL from the
# user's applications.db table ai_usage, with the two breakdowns: by provider and
# by part).
# No manual "Test connection" button: every test is automatic — connecting (save),
# an Edit change, a model change, and selecting an already-connected provider all
# run ONE real probe before anything is saved (BRAIN-003: a real call decides);
# failures save nothing and answer in plain language (ERRORS-001, lib/friendly.py),
# the raw text only in a collapsed Details block. The ONE background slot left is
# the Claude login waiter: "Log in with your account" opens the Terminal and then
# waits for the login, testing on a quiet interval until it answers (the Gmail
# setup's wait-then-test pattern) — the page's spinner + poller follow it.
# No credentials ever touched: stored keys render as hints only.
# ------------------------------------------------------------------------------

# The Intelligence card's provider labels (the logos come from _ai_badge above —
# ONE mapping shared with Home's run details and the Schedule writer card).
_INTELLIGENCE_LABELS = {
    "zai": "Z.ai",
    "claude": "Claude",
    "codex": "Codex (OpenAI)",
    "openrouter": "OpenRouter",
}

# The key-store id that holds a provider's API key (ONEAI-001 step 2: Claude by
# API key is stored under the provider id "anthropic" — the engine exports it as
# ANTHROPIC_API_KEY; every other provider stores under its own id).
_PROVIDER_KEY_IDS = {"claude": "anthropic"}

# Every probe route claims this ONE slot around its real calls, so the synchronous
# connect/model/switch tests and the background Claude login waiter never overlap
# (one test at a time — the owner's rule).
# DEADLOCK-001 (2026-12-14): the old code did `with _PROBE_LOCK:` INSIDE async
# routes around an `await run_in_threadpool(...)` — the lock was taken on the
# event-loop thread, so a second request arriving while a probe ran blocked the
# loop on acquire() and the running request's await could never resume: the whole
# server froze (no /health, SIGTERM ignored, kill -9 needed). The routes now claim
# the slot NON-BLOCKING (_probe_try_begin) and refuse at once with a plain banner
# when a test is already running; only background threads (the Claude login
# waiter) may WAIT on the lock, and the event loop never awaits them holding it.
_PROBE_LOCK = threading.Lock()

# The one plain answer a refused test gives (friendly-banner style, nothing saved).
_PROBE_BUSY_MESSAGE = "A test is already running. Wait a moment, then try again."


def _probe_try_begin():
    """Non-blocking claim of the ONE probe slot (True = claimed — the caller MUST
    _PROBE_LOCK.release() when its test is done, including error exits). False = a
    test is already running (another request, or the login waiter's thread); the
    caller must refuse immediately with _PROBE_BUSY_MESSAGE and save nothing.
    NEVER wait for this lock on the event-loop thread — acquire() there freezes
    the whole server (DEADLOCK-001)."""
    return _PROBE_LOCK.acquire(blocking=False)


def _provider_key_id(provider):
    """The key-store id for a provider's API key ("anthropic" for Claude)."""
    return _PROVIDER_KEY_IDS.get(provider, provider)


def _verified_record(record):
    """BRAIN-003: a stored probe record counts only when the call RAN (real_call)
    and ANSWERED (ok) — a failed real call never reads as connected."""
    return bool(record) and bool(record.get("real_call")) and bool(record.get("ok"))


def _model_choice_value(provider):
    """The model value the card shows for a provider — the saved choice (as a
    provider_models() choice value) or the recommended default. Empty for OpenRouter
    with nothing saved (its free-text field stays empty, showing the placeholder)."""
    return llm.saved_model_choice(provider) or llm.provider_recommended(provider) or ""


def _model_allowed(provider, model):
    """Whether a posted model BELONGS to this provider (the owner's bug G: the page
    once posted the previous provider's model after a switch — each provider's
    model value must belong to that provider, and the server must reject the rest).
    A choice value passes (that is what the select posts); a stored id that carries
    the provider's platform prefix passes when its bare name is a choice (an old
    saved id round-tripping). OpenRouter has no fixed list — any one id passes."""
    model = (model or "").strip()
    choices = llm.provider_models(provider)
    if provider == "openrouter":
        return bool(model)
    if model in choices:
        return True
    prefixes = {
        "zai": ("zai/", "zai-coding-cn/"),
        "claude": (llm.CLAUDE_API_KEY_PREFIX,),
        "codex": ("openai/",),
    }.get(provider, ())
    for prefix in prefixes:
        if model.startswith(prefix) and model[len(prefix):] in choices:
            return True
    return False


def _probe_candidates_for_save(provider):
    """[(model_id, platform_label)] — the real-call candidates for a KEY save, in
    order (BRAIN-003 Stage 3b S2 kept): zai is ONE key that may live on either
    platform — international (api.z.ai) first, then China (open.bigmodel.cn); the
    first that answers names its platform in the flash. Claude's anthropic key
    probes the claude model that fits the api_key method (the saved choice, or the
    recommended default). Every other provider probes exactly the saved choice or
    its APPLICATION_MODELS default — the model a run would run."""
    # Ignore stale model preferences on a new connection. An edit of a
    # working key should retain the user's chosen model for that method.
    connected = _provider_states().get(provider, {}).get("connected")
    value = llm.saved_model_choice(provider) if connected else ""
    if provider == "claude":
        if not value.startswith(llm.CLAUDE_API_KEY_PREFIX):
            value = llm.CLAUDE_API_KEY_PREFIX + model_list.choices("claude")[0]["id"]
    else:
        value = value or llm.provider_recommended(provider) or llm.APPLICATION_MODELS.get(provider)
    return llm.model_probe_candidates(provider, value)


def _probe_reason(line, limit=200):
    """BRAIN-003: the part after `[probe] FAILED (<worker>/<model>): ` in a probe line —
    the raw reason friendly_error maps (it goes ONLY into the Details block).
    Falls back to the whole line (the app-side timeout and start failures carry no
    such prefix); stripped, `limit` chars at most (200 by default), "" becomes
    "it did not answer"."""
    m = re.search(r"^\[probe\] FAILED \([^)]*\): (.*)$", line or "", re.M)
    reason = (m.group(1) if m else (line or "")).strip()[:limit]
    return reason or "it did not answer"


def _claude_login_connected(st):
    """Claude by ACCOUNT login is connected when the app saw the CLI answer (the
    probe sets claude_connected; a failed auto-test clears it again) and the CLI
    binary is still on PATH."""
    return bool(st.get("claude_connected")) and state.claude_cli_path() is not None


def _provider_states():
    """Per-provider connection truth for the Intelligence card's rows (the owner's
    design B: each provider shows ITS OWN status — independent, one/two/all can be
    connected). connected = it can run a round right now AND answered its real
    call: a key provider needs its key + pi + a green real-call verdict; Claude by
    account login needs the CLI + the login state; Claude by API key the stored
    anthropic key + pi + the verdict. `how` is the muted 'with API key' / 'with
    your account' under the row's Connected."""
    st = state.load_state()
    hints = key_store.hints()
    tests = llm._legacy_mapped(st.get("key_test_results") or {})
    pi_ok = state.pi_cli_path() is not None
    method = llm.claude_method()
    states = {}
    for pid in llm.PROVIDER_ORDER:
        if pid == "claude" and method == "api_key":
            connected = "anthropic" in hints and pi_ok and _verified_record(tests.get("claude"))
            how = "with API key"
        elif pid == "claude":
            connected = _claude_login_connected(st)
            how = "with your account"
        else:
            connected = pid in hints and pi_ok and _verified_record(tests.get(pid))
            how = "with API key"
        states[pid] = {"connected": connected, "how": how, "method": method}
    return states


def _intelligence_providers():
    """Keep the saved connection, the AI in use and any credit alert independent."""
    states = _provider_states()
    alerts = credits.alerts()
    brain_id, _, _ = llm.application_brain()
    out = []
    for pid in llm.PROVIDER_ORDER:
        badge = _ai_badge(pid)
        st_pid = states[pid]
        out.append({
            "id": pid,
            "label": _INTELLIGENCE_LABELS[pid],
            "logo": badge["logo"],
            "logo_class": badge["logo_class"],
            "connected": st_pid["connected"],
            "how": st_pid["how"],
            "method": st_pid["method"],
            "key_provider": _provider_key_id(pid),
            "credit_alert": alerts.get(pid),
            "model_value": _model_choice_value(pid),
            "choices": llm.provider_model_choices(pid),
            "in_use": brain_id == pid and st_pid["connected"],
        })
    return out


def _intelligence_context(ctx, selected_provider=None, edit_mode=False):
    """What the Intelligence card (_intelligence_card.html) reads — on Connections
    and, since ANY-USER-001, on the setup page."""
    st = state.load_state()
    ctx["test_mode"] = actions.test_mode()
    ctx["key_help"] = key_store.KEY_HELP
    model_list.refresh_soon()   # due once a day; this page shows the list it has
    ctx["model_suggestion"] = llm.model_suggestion()
    # 3.2 Intelligence — the ONE AI (ONEAI-001). The card renders the provider rows
    # (each with its OWN status), the selected provider's model select and its
    # connect section. ?provider= wins (the browsed provider), else the saved AI,
    # else the first provider (Z.ai) so the page is usable before anything is saved;
    # ?edit=1 changes a key or switches Claude's method. Disconnect is per row.
    # Browsing is independent of the selected AI. Only a successful POST moves it.
    brain_id, _brain_model, _brain_option = llm.application_brain()
    providers = _intelligence_providers()
    ctx["ai_providers"] = providers
    if selected_provider not in {p["id"] for p in providers}:
        selected_provider = None
    ctx["intel_in_use"] = brain_id
    ctx["intel_selected"] = selected_provider or brain_id or llm.PROVIDER_ORDER[0]
    ctx["intel_viewing"] = ctx["intel_selected"] != brain_id
    selected = next(p for p in providers if p["id"] == ctx["intel_selected"])
    ctx["intel"] = selected
    ctx["edit_mode"] = bool(edit_mode) and bool(selected["connected"])
    if selected["id"] == "claude":
        ctx["claude_cli"] = state.claude_cli_path()
        tools = st.get("claude_tools")
    else:
        ctx["key_hint"] = key_store.hints().get(_provider_key_id(selected["id"]))
        record = (llm._legacy_mapped(st.get("key_test_results") or {})).get(selected["id"]) or {}
        ctx["key_test"] = record
        tools = record.get("tools")
    # SYSCHECK-001: the selected provider's stored probe-tools verdict (display text
    # derived here; the stored record's own shape stays untouched).
    ctx["sel_tools_text"] = _tools_verdict_text(tools.get("line")) if tools else None
    ctx["sel_tools_ok"] = bool(tools.get("ok")) if tools else None
    # The ONE background slot left is the Claude login waiter ("Log in with your
    # account": the Terminal opens, the waiter quietly tests until the login
    # answers). While it runs the card shows the shared spinner + "Testing Claude…"
    # and the page's poller follows it; its answer shows as the result banner.
    ctx["test_running"] = _CONN_TEST["running"]
    ctx["connection_test"] = None if _CONN_TEST["running"] else (st.get("connection_test") or {})
    ctx["intel_label"] = _INTELLIGENCE_LABELS.get(ctx["intel_selected"], ctx["intel_selected"])


def connections_context(action_name=None, action_result=None, selected_provider=None,
                        usage_period="day", edit_mode=False, telemetry_banner=None):
    ctx = base_context("connections")
    _status, st = state.compute_status()
    ctx["chrome_installed"] = state.chrome_installed()
    ctx["test_mode"] = actions.test_mode()
    ctx["action_name"] = action_name
    ctx["action_result"] = action_result

    # 3.1 Job boards — the LinkedIn card's status sits on the title row's right.
    ctx["linkedin_connected"] = bool(_status["linkedin_confirmed"])

    _intelligence_context(ctx, selected_provider, edit_mode)

    ctx["telemetry_on"] = telemetry_notice.enabled()
    ctx["notice"] = telemetry_notice
    ctx["telemetry_banner"] = telemetry_banner

    # 3.3 AI usage — synced from the trace files into the user's applications.db,
    # then totalled by period with SQL (day = last 24 h, week = 7, month = 30).
    usage.sync()
    ctx["usage_period"] = usage_period
    ctx["usage"] = usage.totals(usage_period)
    return ctx


@app.get("/connections")
async def connections(request: Request):
    flashed = flash_pop("connections")
    selected = (request.query_params.get("provider") or "").strip()
    period = (request.query_params.get("usage") or "").strip()
    if period not in usage.PERIODS:
        period = "day"
    edit = (request.query_params.get("edit") or "").strip() == "1"
    return render(request, "connections.html",
                  connections_context(flashed.get("action_name"), flashed.get("action_result"),
                                      selected_provider=selected or None,
                                      usage_period=period, edit_mode=edit,
                                      telemetry_banner=flashed.get("telemetry_banner")))


@app.post("/connections/application-brain")
async def connections_application_brain(request: Request):
    """Explicit Select or Save model. Check the provider's own saved model on a
    switch, never a model from a different provider. Only a successful probe can
    change the engine choice; a failed test leaves the old selection in place."""
    form = await request.form()
    brain = (form.get("brain") or "").strip()
    model_provider = (form.get("model_provider") or "").strip() or brain
    posted_model = (form.get("model") or "").strip()
    label = _INTELLIGENCE_LABELS.get(brain, brain)

    def _back():
        # reopen on the provider the form was about, so its connect section shows
        return redirect("connections", "#intelligence",
                        query="?provider={}".format(brain) if brain else "")

    # One test at a time — WITHOUT ever blocking the event loop (DEADLOCK-001):
    # the old code did `with _PROBE_LOCK:` around the awaited probe, so a second
    # request arriving while a probe ran blocked the loop on acquire() and froze
    # the whole server. The slot is claimed non-blocking; when a test is already
    # running (another request or the Claude login waiter), this route answers at
    # once with the plain banner and saves nothing.
    if not _probe_try_begin():
        activity.log_event("action", name="application_brain", ok=False,
                           brain=brain, reason="busy")
        flash("connections", action_name="application_brain",
              action_result={"ok": False, "message": _PROBE_BUSY_MESSAGE})
        return _back()
    try:
        # A stale model form can never trigger a call after disconnect.
        if "model_provider" in form and brain == model_provider and not _provider_states().get(brain, {}).get("connected"):
            flash("connections", action_name="application_brain",
                  action_result={"ok": False, "message": "Connect this provider before choosing a model."})
            return _back()
        # Each provider's model belongs to that provider: a provider switch posts the
        # rendered field of the OLD provider — discard it, use the new provider's own.
        if brain != model_provider:
            model = _model_choice_value(brain)
        else:
            model = posted_model or _model_choice_value(brain)

        try:
            option = llm.validate_application_brain(brain, model)
        except ValueError as exc:
            activity.log_event("action", name="application_brain", ok=False, brain=brain,
                               reason=_log_reason(str(exc)))
            flash("connections", action_name="application_brain",
                  action_result={"ok": False, "message": str(exc)})
            return _back()
        # The owner's bug G, server side: a model that is not one of THIS provider's
        # choices never reaches a probe — it would test (and could even store) another
        # provider's model under this provider's name.
        if posted_model and brain == model_provider and not _model_allowed(brain, posted_model):
            activity.log_event("action", name="application_brain", ok=False, brain=brain,
                               reason="model does not belong to this provider")
            flash("connections", action_name="application_brain", action_result={
                "ok": False,
                "message": "That model doesn't belong to {}. Pick one from the list.".format(label),
            })
            return _back()

        worker = option["harness"]  # "claude" or "pi" — the run's own harness
        candidates = llm.model_probe_candidates(brain, model)
        winner = None
        winner_platform = ""
        reasons = []
        for candidate, platform in candidates:
            probe = await run_in_threadpool(actions.probe_intelligence, worker, candidate)
            if probe["ok"]:
                winner, winner_platform = candidate, platform
                break
            reasons.append(_probe_reason(probe.get("line")))
        activity.log_event("action", name="application_brain", ok=bool(winner),
                           brain=brain, model=(winner or model)[:80],
                           reason=None if winner else _log_reason(" — ".join(reasons) or "no candidate answered"))
        if not winner:
            fr = friendly.friendly_error(label, " — ".join(reasons) or "it did not answer",
                                         action="testing")
            previous = llm.application_brain()[0]
            if previous and previous != brain:
                fr["message"] += " {} stays as the AI.".format(
                    _INTELLIGENCE_LABELS.get(previous, previous))
            if any(credits.exhausted(r) for r in reasons):
                credits.record(brain, True)
            elif brain == "claude" and llm.claude_method() == "login" and any(
                    re.search(r"not logged in|please run /login|login expired", r, re.I) for r in reasons):
                state.update_state(claude_connected=False)
            flash("connections", action_name="application_brain",
                  action_result={"ok": False, "message": fr["message"],
                                 "details": fr["details"]})
            return _back()
        model = winner
        option = llm.set_application_brain(brain, model)
        credits.record(brain, False)
        if brain == "claude":
            # the probe that answered WAS this call — refresh the checked-at stamp
            state.update_state(claude_probe_checked_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                               connection_test=None)
        else:
            # record the verdict so the row says connected with THIS model, like a key save
            # does — per provider now: other providers' verdicts stay (their keys stay too)
            results = state.load_state().get("key_test_results") or {}
            results[brain] = {"ok": True, "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                              "real_call": True, "model": model}
            state.update_state(key_test_results=results, connection_test=None)
        # SYSCHECK-001: the test's real call just answered — same as a key save, ONE
        # probe-tools call now (worker = the run's own harness), verdict kept with the
        # connection. It never undoes the connection this probe just made.
        tools = await run_in_threadpool(actions.probe_tools, option["harness"], model)
        _store_tools_verdict(brain, tools, is_claude=(brain == "claude"))
        activity.log_event("action", name="probe_tools", ok=bool(tools.get("ok")),
                           provider=brain, worker=option["harness"], model=model[:80])
        message = "Applications will be filled in by {} with {} — tested, it answered.".format(
            option["label"], model)
        if winner_platform:
            message = "Applications will be filled in by {} ({}) with {} — tested, it answered.".format(
                option["label"], winner_platform, model)
        if state.own_launch_agent_plists():
            message += " Your daily run uses it from its next start."
        flash("connections", action_name="application_brain", action_result={"ok": True, "message": message})
        return redirect("connections", "#intelligence")
    finally:
        _PROBE_LOCK.release()


@app.post("/connections/linkedin/launch")
async def connections_linkedin_launch(request: Request):
    result = actions.launch_linkedin_chrome()
    if not result.get("ok"):
        # ERRORS-001: the launcher's own message stays the banner's main line (it is
        # already plain); the raw output goes ONLY into the collapsed Details block,
        # scrubbed and capped, like every other error banner on this page.
        raw = "\n".join(part for part in (result.get("message"), result.get("stdout"),
                                           result.get("stderr")) if part).strip()
        fr = friendly.friendly_error("LinkedIn", raw, action="opening")
        result["details"] = fr["details"]
    activity.log_event(
        "action", name="linkedin_launch", ok=bool(result.get("ok")),
        message=(result.get("message") or result.get("stderr") or "")[:200],
    )
    flash("connections", action_name="linkedin_launch", action_result=result)
    return redirect("connections", "#linkedin")


@app.get("/connections/linkedin/status")
async def linkedin_status():
    login_status = state.linkedin_login_status()
    confirmed = bool(state.load_state().get("linkedin_confirmed"))
    return JSONResponse({"status": login_status, "confirmed": confirmed})


# --- The ONE background test slot: the Claude login waiter ---------------------
# PAGES-001 step 3 rework: there is no manual "Test connection" button — every
# connect/model/switch test is synchronous inside its save route (the card's JS
# shows the shared spinner while the POST runs). The ONE async flow left is
# "Log in with your account": the Terminal window opens and the login happens OUT-
# SIDE the app, so the waiter follows the Gmail setup's wait-then-test pattern — a
# flag + lock, a daemon thread, ONE probe per interval until the login answers (or
# the window closes), the result persisted in app_state (key connection_test) so
# the page's poller + reload show it. One at a time: a second POST while it waits
# starts nothing.
_CONN_TEST = {"running": False}
_CONN_TEST_LOCK = threading.Lock()
_LOGIN_WAIT_TOTAL_S = 12 * 60   # the whole wait window (tests shrink this)
_LOGIN_WAIT_INTERVAL_S = 45     # between probes while the login is pending


def _claude_login_wait_start():
    """Starts ONE background login waiter — a no-op while one is already running
    (True iff a new run started)."""
    with _CONN_TEST_LOCK:
        if _CONN_TEST["running"]:
            return False
        _CONN_TEST["running"] = True
    threading.Thread(target=_claude_login_wait_loop, daemon=True,
                     name="claude-login-wait").start()
    return True


def _claude_login_wait_loop():
    """The waiter's body: probe the Claude CLI login on a quiet interval until it
    answers (the user is signing in in the Terminal window — a failed probe just
    means "not yet"), then either set Claude as the AI (login method, its real
    call) or store the plain-language failure. Never raises — a crash still stores
    a contract-shaped failure, because the page must always get an answer."""
    try:
        deadline = time.monotonic() + _LOGIN_WAIT_TOTAL_S
        result = {"ok": False}
        raw = ""
        while True:
            # THIS is a background thread: waiting its turn on _PROBE_LOCK here is
            # fine — the event loop never runs this code (DEADLOCK-001).
            with _PROBE_LOCK:
                result = actions.probe_claude()
            if result.get("ok"):
                break
            raw = (result.get("stderr") or result.get("message")
                   or result.get("stdout") or "").strip()
            if credits.exhausted(raw):
                break  # The account answered; polling the login cannot replenish credit.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_LOGIN_WAIT_INTERVAL_S, remaining))
        model = llm.APPLICATION_MODELS["claude"]
        if result.get("ok"):
            credits.record("claude", False)
            state.update_state(
                claude_connected=True,
                claude_probe_checked_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            )
            line = "Claude answered — set as the AI for applications ({}).".format(model)
            try:
                llm.set_claude_method("login")
                llm.set_application_brain("claude", model)
            except ValueError as exc:
                line = "Claude answered — not set as the AI for applications: {}".format(exc)
            # Background thread again — blocking on the slot is allowed HERE only.
            with _PROBE_LOCK:
                tools = actions.probe_tools("claude", model)
            _store_tools_verdict("claude", tools, is_claude=True)
            activity.log_event("action", name="probe_tools", ok=bool(tools.get("ok")),
                               provider="claude", worker="claude", model=model[:80])
            record = {"ok": True, "status": "answered", "provider": "claude",
                      "model": model, "line": line}
        else:
            if credits.exhausted(raw):
                credits.record("claude", True)
            else:
                state.update_state(claude_connected=False)
            fr = friendly.friendly_error("Claude", raw or "Claude did not answer",
                                         action="connecting to")
            if not credits.exhausted(raw):
                fr["message"] += " Give it another go with the login button."
            record = {"ok": False, "status": "failed", "provider": "claude",
                      "model": "", "line": fr["message"], "details": fr["details"]}
        record["at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        state.update_state(connection_test=record)
        activity.log_event("action", name="claude_login_wait", ok=bool(record["ok"]),
                           status=record.get("status"),
                           reason=None if record["ok"] else _log_reason(record.get("details")))
    except Exception as exc:  # never let the waiter take the server down
        state.update_state(connection_test={
            "ok": False, "status": "failed", "provider": "claude", "model": "",
            "line": "Something went wrong while connecting to Claude. Try again; if it "
                    "keeps happening, open Details and send them to us.",
            "details": str(exc)[:600],
            "at": datetime.now().strftime("%Y-%m-%d %H:%M")})
    finally:
        # Clear the running flag LAST — the poller reads it as "done, reload for the
        # result", so the stored record must already be in place when the flag flips.
        with _CONN_TEST_LOCK:
            _CONN_TEST["running"] = False


@app.get("/connections/test/status")
async def connections_test_status():
    return JSONResponse({"running": _CONN_TEST["running"],
                         "result": state.load_state().get("connection_test")})


@app.post("/connections/claude/open-terminal")
async def connections_claude_terminal(request: Request):
    """"Log in with your account" (Claude only): opens the Terminal window with the
    Claude CLI login, then starts the background waiter — it quietly tests until
    the login answers (or the window closes) and, on an answer, sets Claude as the
    AI with the LOGIN method (the chosen method is the only one used from then on).
    The page shows the shared spinner + "Testing Claude…" while it waits."""
    result = actions.open_terminal_for_claude_login()
    started = bool(result.get("ok")) and _claude_login_wait_start()
    activity.log_event("action", name="claude_terminal", ok=bool(result.get("ok")),
                       waiter=started,
                       reason=None if result.get("ok") else
                       _log_reason(result.get("message") or result.get("details")))
    flash("connections", action_name="claude_terminal", action_result=result)
    return redirect("connections", "#intelligence", query="?provider=claude")


# --- Intelligence: API keys (Z.ai / OpenRouter / Codex) -----------------------

@app.post("/connections/keys/save")
async def connections_keys_save(request: Request):
    """Add an API key — tested on save (BRAIN-003): store -> cheap check (does the key
    authenticate?) -> the real call (the run's own probe, actions.probe_intelligence)
    -> keep and select, or roll back the key AND this provider's earlier verdict,
    saying why in plain language (ERRORS-001: the raw text only in Details). Since
    ONEAI-001 / PAGES-001 step 3 the store may hold keys for SEVERAL providers — one
    active AI, the others stay stored so switching back is one click — so a save no
    longer disconnects the other providers: keys.py's save_key still writes ONLY this
    provider's entry, and the route puts the others back before anything is probed.
    For zai the real call runs per platform candidate (S2: `zai/<model>` international
    first, then `zai-coding-cn/<model>` China); the first platform that answers names
    itself in the flash. For Claude's card the posted provider is "anthropic": on an
    answered probe the connection METHOD becomes api_key (llm.set_claude_method — the
    chosen method is the only one used from then on) and Claude becomes the AI with
    the anthropic model that answered."""
    form = await request.form()
    provider = (form.get("provider") or "").strip()
    brain_id = "claude" if provider == "anthropic" else provider
    label = (key_store.PROVIDERS.get(provider) or {}).get("label", provider) \
        if provider != "anthropic" else _INTELLIGENCE_LABELS["claude"]
    # the plain-language answers name the provider the way the CARD does ("Z.ai",
    # not the key store's longer "Z.ai (GLM)")
    card_label = _INTELLIGENCE_LABELS.get(brain_id, label)
    # One test at a time — WITHOUT ever blocking the event loop (DEADLOCK-001, see
    # _probe_try_begin): a POST arriving while another test runs is refused at once
    # with the plain banner — BEFORE the key is written, so a refused save stores
    # nothing at all.
    if not _probe_try_begin():
        activity.log_event("action", name="key_save", ok=False, provider=provider,
                           reason="busy")
        flash("connections", action_name="key_save",
              action_result={"ok": False, "message": _PROBE_BUSY_MESSAGE})
        return redirect("connections", "#intelligence",
                        query="?provider={}".format(brain_id))
    try:
        before = key_store.snapshot()
        had_key = provider in before
        previous_test = (llm._legacy_mapped(state.load_state().get("key_test_results") or {})).get(brain_id)
        ok, payload = key_store.save_key(provider, form.get("key"))  # writes ONLY this entry
        result = {"ok": bool(ok)}
        if ok:
            # keys.py writes a whole store; put the OTHER providers' keys back alongside
            # the new entry — one active AI, many stored keys (ONEAI-001).
            others = {pid: entry for pid, entry in before.items() if pid != provider}
            if others:
                merged = dict(others)
                merged.update(key_store.snapshot())
                key_store.restore(merged)

        def _verdict_rollback():
            # BRAIN-003 record rule: on failure THIS provider's verdict goes back to what
            # it was before the attempt — the still-stored older key keeps its own verdict;
            # a provider with no key before gets the failure recorded (real_call per the
            # cheap check, model = the last candidate tried). Other providers untouched.
            results = state.load_state().get("key_test_results") or {}
            if had_key:
                if previous_test is not None:
                    results[brain_id] = previous_test
                else:
                    results.pop(brain_id, None)
            else:
                results[brain_id] = {"ok": False, "at": now,
                                     "real_call": bool(test["ok"]),
                                     "model": _probe_candidates_for_save(brain_id)[-1][0]}
            state.update_state(key_test_results=results)

        if ok:
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            # Save = validate = persist ONLY if the provider accepts the key (Luis,
            # 2026-11-08: "if failed, why saved?") AND the real call answers (BRAIN-003:
            # the cheap GET alone no longer decides — a Coding-Plan key only answers on
            # the coding endpoint the run itself uses). Any failure restores the whole
            # store from `before` — the store only holds keys that passed their tests.
            test = await run_in_threadpool(key_store.test_key, provider)
            probe = {"ok": False, "rc": None, "line": ""}
            winner = None
            winner_platform = ""
            reasons = []
            model = ""
            if test["ok"]:
                for model, platform in _probe_candidates_for_save(brain_id):
                    # every key (including Anthropic's) runs through pi — the run's own
                    # harness for the api_key method; the probe is the deciding real call
                    probe = await run_in_threadpool(actions.probe_intelligence, "pi", model)
                    if probe["ok"]:
                        winner = (model, platform)
                        break
                    reasons.append(_probe_reason(probe.get("line"), 200))
            activity.log_event("action", name="key_test", ok=bool(test["ok"]), provider=provider,
                               real_call=bool(test["ok"]), probe_rc=probe.get("rc"), candidate=model,
                               reason=None if test["ok"] else _log_reason(test.get("message")))
            if test["ok"] and winner:
                model = winner[0]
                # THIS provider's record only — every other provider keeps its own verdict
                # (its key stays stored too). Claude's verdict lives under "claude" (the
                # api_key method reads it there, exactly like llm.application_options).
                results = state.load_state().get("key_test_results") or {}
                credits.record(brain_id, False)
                results[brain_id] = {"ok": True, "at": now,
                                     "real_call": True, "model": model}
                state.update_state(key_test_results=results, connection_test=None)
                # BRAIN-003: answering IS the decision — this provider becomes the AI for
                # applications (the previous active AI simply stops being the choice; its
                # key and verdict stay for switching back). An unreplaceable older choice
                # (ValueError) stays and the flash says so.
                if brain_id == "claude":
                    llm.set_claude_method("api_key")   # ONLY this method is used from now on
                    message = "Claude answered with {} — saved and set as the AI for applications.".format(model)
                elif provider == "zai":
                    message = "{} answered as a Coding-Plan key ({}) with {} — saved and set as the AI for applications.".format(
                        label, winner[1], model)
                else:
                    message = "{} answered with {} — saved and set as the AI for applications.".format(label, model)
                try:
                    llm.set_application_brain(brain_id, model)
                except ValueError as exc:
                    message += " Not set as the AI for applications: {}".format(exc)
                # SYSCHECK-001: the key's real call just answered — right now (never
                # speculatively) ONE more real call asks whether THIS brain sees the MCP
                # tools a round needs. A failed tools check does NOT undo the connection
                # (it answered); the verdict is stored WITH this record and shows on the
                # card + Home's system line.
                tools = await run_in_threadpool(actions.probe_tools, "pi", model)
                _store_tools_verdict(brain_id, tools, is_claude=(brain_id == "claude"))
                activity.log_event("action", name="probe_tools", ok=bool(tools.get("ok")),
                                   provider=brain_id, worker="pi", model=model[:80],
                                   reason=None if tools.get("ok") else _log_reason(tools.get("line")))
                result = {"ok": True, "message": message}
            elif test["ok"]:
                # BRAIN-003 Stage 3b: no candidate answered (zai: neither platform; the
                # others: their one probe failed) — the store comes back whole (this
                # provider's previous key included, the others were never touched), and
                # the plain answer (ERRORS-001) carries the raw reasons in Details.
                key_store.restore(before)
                _verdict_rollback()
                fr = friendly.friendly_error(card_label, " — ".join(reasons) or "it did not answer",
                                             action="connecting to")
                if any(credits.exhausted(r) for r in reasons):
                    if not had_key:
                        credits.record(brain_id, True)
                    fr["message"] = "{} is out of credits. Top up and try again.".format(card_label)
                elif provider == "zai":
                    fr["message"] = ("{} did not accept this key on either platform — check it and paste it again. "
                                     "For a pay-per-token key use OpenRouter.").format(card_label)
                if before:
                    fr["message"] += " Your previous connection is still in place."
                result = {"ok": False, "message": fr["message"], "details": fr["details"]}
            else:
                key_store.restore(before)
                _verdict_rollback()
                fr = friendly.friendly_error(card_label, test["message"], action="saving your key for")
                if not had_key and credits.exhausted(test["message"]):
                    credits.record(brain_id, True)
                result = {"ok": False, "message": fr["message"], "details": fr["details"]}
            # one key_save event carrying the FINAL outcome (persisted or rolled back)
            # — never the intermediate mechanical write (CM review, 2026-11-08).
            activity.log_event("action", name="key_save", ok=bool(result["ok"]), provider=provider,
                               tested=bool(test["ok"]), real_call=bool(test["ok"]),
                               probe_rc=probe.get("rc"), candidate=model,
                               reason=None if result["ok"] else _log_reason(fr["details"]))
        else:
            result["message"] = payload if isinstance(payload, str) else "Could not save that key."
            activity.log_event("action", name="key_save", ok=False, provider=provider,
                               reason="no readable result")
        flash("connections", action_name="key_save", action_result=result)
        # back onto the provider the form was about — its section shows the outcome
        back_provider = brain_id
        return redirect("connections", "#intelligence", query="?provider={}".format(back_provider))
    finally:
        _PROBE_LOCK.release()


@app.post("/connections/credits/dismiss")
async def connections_dismiss_credit(request: Request):
    form = await request.form()
    pid, token = form.get("brain"), form.get("event")
    if pid in llm.PROVIDER_ORDER and token and credits.alerts().get(pid) == token:
        dismissed = dict(state.load_state().get("dismissed_credits") or {})
        dismissed[pid] = token
        state.update_state(dismissed_credits=dismissed)
    return redirect("connections", "#intelligence")


@app.post("/connections/disconnect")
@app.post("/connections/keys/remove", name="connections_keys_remove")
async def connections_disconnect(request: Request):
    """Disconnect a single key or detach the Claude login from JobApply only.
    Keep the old key-removal URL for previously rendered pages."""
    form = await request.form()
    old_key = (form.get("provider") or "").strip()
    brain = ("claude" if old_key == "anthropic" else old_key) or form.get("brain")
    if brain not in llm.PROVIDER_ORDER:
        return redirect("connections", "#intelligence")
    label = _INTELLIGENCE_LABELS[brain]

    def back(ok, message):
        flash("connections", action_name="key_remove", action_result={"ok": ok, "message": message})
        return redirect("connections", "#intelligence", query="?provider=" + brain)

    # A probe can restore a snapshot on failure. Never race it or a pending login.
    if _CONN_TEST["running"] or not _probe_try_begin():
        return back(False, _PROBE_BUSY_MESSAGE)
    try:
        method = llm.claude_method() if brain == "claude" else "api_key"
        if ("api_key" if old_key else form.get("method")) != method:
            return back(False, "The connection changed. Check the current method and try again.")
        provider = _provider_key_id(brain)
        st = state.load_state()
        if method == "api_key" and provider not in key_store.hints():
            return back(False, "No key is stored under that name.")
        if method == "login" and not st.get("claude_connected"):
            return back(False, "Claude is already disconnected.")
        changes = {}
        selected = llm._current_id(st.get("application_brain") or "") == brain
        if selected:
            # Scheduled jobs read run_config even with the UI closed. An empty
            # WORKER would silently default to Claude; use an explicit refusal.
            actions.set_run_config_keys({"WORKER": "disconnected", "WORKER_MODEL": "disconnected"})
            changes.update(application_brain=None, application_model=None)
        if method == "api_key":
            key_store.remove_key(provider)
            results = llm._legacy_mapped(st.get("key_test_results") or {})
            results.pop(brain, None)
            changes.update(key_test_results=results)
        if brain == "claude":
            changes.update(claude_connected=False, claude_tools=None,
                           claude_probe_checked_at=None, connection_test=None)
        state.update_state(**changes)
        activity.log_event("action", name="key_remove", ok=True, provider=provider, cleared=selected)
        message = label + (" key removed." if method == "api_key" else " disconnected from JobApply.")
        if selected:
            message += " Select or connect another AI before the next run."
        return back(True, message)
    finally:
        _PROBE_LOCK.release()


# ------------------------------------------------------------------------------
# SCHEDULE (PAGES-001 step 2, owner plan 2026-12-10) — four cards, top to bottom:
# the on/off status card ("Activate" when off — enabled only when the SAME three
# readiness truths as Home are done — and "Turn off", a real uninstall, when
# installed), the settings card (auto-saves on every change — no "Save & install";
# a TIME change while installed re-renders + re-installs in the same request, mode
# and count need NO reinstall because every round reads run_config.txt fresh), the
# Email (Gmail) card (title row: logo left, status right — the Home mark + "Gmail
# connected and ready" / "Check your Gmail" / "Not set up", or the spinner + the
# current step while the setup runs; ONE button only when not ready — "Set up
# Gmail" runs the consent flow, THEN waits for its tokens (poll 2 s, up to 10 min),
# then reader install and one read-only test in order in ONE background thread; the
# test also reads the connected address and the page compares it with the profile's
# identity.email_external) and the Writer card (which AI writes + ONE test call in a
# background thread).
# run_config.txt under the data root stays the engine's truth for MODE /
# MAX_APPLIES_PER_RUN (the routine reads the file fresh at the start of every
# round); app_state mirrors what the page shows. launchd only happens on Activate
# (and on a time change while installed) — the APP_TEST stubs keep tests off the
# real ~/Library/LaunchAgents, and all real schedules stay OFF until the owner
# says otherwise.
# ------------------------------------------------------------------------------

# The daily run time lives on a 15-minute grid (owner, PAGES-001 step 2 follow-up:
# the minute select offers ONLY 00/15/30/45, 00 preselected). A saved time off the
# grid (05:01, 07:22 — typed-time-era data) shows as HH:00 and installs as HH:00.
_SCHEDULE_MINUTES = ("00", "15", "30", "45")


def effective_run_time(raw):
    """The ONE source of the effective daily run time: the minute snaps to the
    15-minute grid (off-step minutes become :00, the hour is kept). The status line,
    the selects, Activate and every reinstall read THIS — the page can never show
    one time and install another; a successful settings save writes the snapped
    time back, so stored data converges onto the grid."""
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(raw or ""))
    hour = m.group(1).zfill(2) if m else "05"
    minute = m.group(2) if m else "00"
    if minute not in _SCHEDULE_MINUTES:
        minute = "00"
    return "{}:{}".format(hour, minute)


# The writer test's one background slot (write.sh takes ~45 s with GLM) — the same
# pattern as the system check: a flag + lock, a daemon thread, the result persisted
# in app_state (key writer_test) so it survives a reload. One test at a time.
_WRITER_TEST = {"running": False}
_WRITER_TEST_LOCK = threading.Lock()


def _writer_test_start():
    """Starts one background writer test — a no-op while one is already running
    (True iff a new run started)."""
    with _WRITER_TEST_LOCK:
        if _WRITER_TEST["running"]:
            return False
        _WRITER_TEST["running"] = True
    threading.Thread(target=_writer_test_run_and_store, daemon=True, name="writer-test").start()
    return True


def _writer_test_run_and_store():
    """The writer test's background thread body: ONE actions.writer_test() call,
    then the result {ok, status, text, model, at} into app_state key writer_test so
    it shows after a reload. Never raises — a crash still stores a contract-shaped
    failure, because the page must always get an answer."""
    try:
        result = actions.writer_test()
    except Exception as exc:  # never let the test take the server down
        result = {"ok": False, "status": "error", "answer": "",
                  "reason": str(exc)[:200], "model": ""}
    record = {
        "ok": bool(result.get("ok")),
        "status": str(result.get("status") or ("answered" if result.get("ok") else "error")),
        "text": str(result.get("answer") or "").strip(),
        "model": str(result.get("model") or "").strip(),
        "reason": str(result.get("reason") or "")[:300],
        "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    try:
        state.update_state(writer_test=record)
    except OSError as exc:
        print("[writer-test] could not persist the result: {}".format(exc))
    activity.log_event("action", name="writer_test", ok=record["ok"], status=record["status"],
                       reason=None if record["ok"] else
                       _log_reason(record.get("line") or record.get("details") or record.get("message")))
    # Clear the running flag LAST — the poller reads it as "done, result ready",
    # so the stored record must already be in place when the flag flips.
    with _WRITER_TEST_LOCK:
        _WRITER_TEST["running"] = False


def _writer_line(result, running):
    """(line_class, line_text) for the writer card's status line — the server's
    initial render; the page's poller derives the same from GET /schedule/writer-test."""
    if running:
        return "off", "Writing…"
    if not result:
        return "off", "Not tested yet"
    if result.get("status") == "answered" and result.get("ok"):
        return "on", "Writer test ok"
    if result.get("status") == "skip":
        return "off", "Writer skipped the test"
    return "bad", "The writer test failed"


# The Gmail setup's one background slot (the writer-test pattern: one at a time, the
# result persisted in app_state key gmail_setup = {ok, step, message, at} so it
# survives a reload). ONE click does the whole chain (owner, step-2 second follow-up):
# when the click finds Gmail NOT connected, the thread FIRST waits for gmail_connect's
# tokens (the consent flow the same click started in the browser) and then continues
# with the reader install (only when the round's MAIL_READY test fails) and ONE
# read-only Gmail test — no second click.
_GMAIL_SETUP = {"running": False, "step": ""}
_GMAIL_SETUP_LOCK = threading.Lock()
# The current step in plain words (the loading state, shown next to the spinner —
# owner: "add a loading animation so people know this is working"). The ONE end
# message's step words live in lib/friendly.py (ERRORS-001: friendly_gmail_setup).
_GMAIL_SETUP_STEPS = {
    "signin_wait": "Waiting for the Google sign-in in your browser…",
    "reader_install": "Installing the email reader…",
    "gmail_test": "Testing Gmail…",
}
# How long the setup thread waits for the Google sign-in (ten minutes — the consent
# flow's own browser timeout is the same order) and how often it checks for the
# tokens. Read at CALL time, so tests can shrink the wait instead of sleeping.
_GMAIL_SIGNIN_TIMEOUT_S = 600
_GMAIL_SIGNIN_POLL_S = 2


def _gmail_connect_fail_reason():
    """The consent process's short failure reason: the LAST line it printed (its own
    tag prefixes stripped — the same log tail the onboarding door already shows; the
    script never prints token material, only step names and error text)."""
    line = ""
    try:
        if os.path.isfile(_GMAIL_CONNECT_LOG):
            with open(_GMAIL_CONNECT_LOG, encoding="utf-8", errors="replace") as fh:
                for raw in fh.readlines():
                    stripped = raw.strip()
                    if stripped:
                        line = stripped
    except OSError:
        pass
    for prefix in ("FAILED: ", "MISSING_DEPS: ", "NO_CREDENTIALS: ", "CONNECTED: ",
                   "CONSENT: ", "DONE: ", "OK ("):
        if line.startswith(prefix):
            line = line[len(prefix):]
            break
    return (line or "the Google sign-in did not finish")[:140]


def _gmail_wait_for_signin():
    """Waits (poll every 2 s, up to 10 minutes) for the read-only token to appear
    after the click started the consent flow — ONE click does everything (owner,
    step-2 second follow-up). Returns None when the token is in place, else a SHORT
    reason for the stop message: the consent process's own last stdout line when it
    exited non-zero, or the fixed words when the wait ran out. The timeout/poll
    constants are read at call time so tests can shrink the wait."""
    deadline = time.monotonic() + _GMAIL_SIGNIN_TIMEOUT_S
    while time.monotonic() < deadline:
        if os.path.isfile(paths.shadow("claude_applicator/inbox_reader/token.json")):
            return None
        proc = _gmail_proc["proc"]
        if proc is not None and proc.poll() is not None and proc.returncode != 0:
            return _gmail_connect_fail_reason()
        time.sleep(_GMAIL_SIGNIN_POLL_S)
    return "the Google sign-in was not finished"


def _gmail_setup_start(wait_for_signin=False):
    """Starts one background Gmail setup — a no-op while one is already running
    (True iff a new run started). wait_for_signin: the click found Gmail NOT
    connected, so the consent flow starts (or is already running) and the thread
    first waits for the tokens before installing + testing — ONE click does it all."""
    with _GMAIL_SETUP_LOCK:
        if _GMAIL_SETUP["running"]:
            return False
        _GMAIL_SETUP["running"] = True
        _GMAIL_SETUP["step"] = "signin_wait" if wait_for_signin else ""
    threading.Thread(target=_gmail_setup_run_and_store, args=(wait_for_signin,),
                     daemon=True, name="gmail-setup").start()
    return True


def _gmail_setup_run_and_store(wait_for_signin=False):
    """The Gmail setup's background thread body, ONE click end to end (owner,
    step-2 second follow-up): (1) when the click found Gmail NOT connected — wait
    for gmail_connect's tokens (poll every 2 s, up to 10 minutes; a timeout or a
    consent process that exited non-zero stops here), (2) install the reader if the
    round's own MAIL_READY test fails (actions.install_mail_reader — idempotent),
    (3) ONE read-only Gmail test (actions.gmail_test) that now also reads the
    connected address with the same process's one users().getProfile call. Ends in
    ONE stored message — ok → "Gmail is connected. Now turn on the email check.
    ok."; failure → "Gmail setup stopped at <step>: <short reason>." The test's
    verdict {ok, reason, address, at} is stored (key gmail_test); the address lives
    ONLY in app_state and on the user's own page — never in activity or stdout logs.
    Never raises; the running flag clears LAST (the stored record must be in place
    when the poller sees "done" — see the writer test's lesson)."""
    step_tag = "gmail_test"
    outcome = None    # the ONE end record — ok or the failure that stops the sequence
    test_record = None

    def now():
        return datetime.now().strftime("%Y-%m-%d %H:%M")

    try:
        if wait_for_signin:
            step_tag = "signin_wait"
            with _GMAIL_SETUP_LOCK:
                _GMAIL_SETUP["step"] = step_tag
            fail_reason = _gmail_wait_for_signin()
            if fail_reason is not None:
                # ERRORS-001: the fixed timeout keeps the owner's exact wording; any
                # other sign-in failure (the consent process's last log line — engine
                # text) becomes the plain sentence, the raw line only in Details.
                fr = friendly.friendly_gmail_setup("signin_wait", fail_reason)
                outcome = {"ok": False, "step": step_tag,
                           "message": fr["message"], "details": fr["details"],
                           "at": now()}
        if outcome is None:
            reader = actions.gmail_reader_status()
            if not reader.get("ready"):
                step_tag = "reader_install"
                with _GMAIL_SETUP_LOCK:
                    _GMAIL_SETUP["step"] = step_tag
                install = actions.install_mail_reader()
                if not install.get("ok"):
                    reason = str(install.get("line") or install.get("stderr")
                                 or "the install failed").strip()[:140]
                    fr = friendly.friendly_gmail_setup("reader_install", reason)
                    outcome = {"ok": False, "step": step_tag,
                               "message": fr["message"], "details": fr["details"],
                               "at": now()}
        if outcome is None:
            with _GMAIL_SETUP_LOCK:
                _GMAIL_SETUP["step"] = "gmail_test"
            test = actions.gmail_test()
            test_record = {"ok": bool(test.get("ok")),
                           "reason": str(test.get("reason") or "")[:200],
                           "address": str(test.get("address") or "").strip()[:200],
                           "at": now()}
            if test_record["ok"]:
                outcome = {"ok": True, "step": "",
                           "message": "Gmail is connected. Now turn on the email check.",
                           "details": "", "at": test_record["at"]}
            else:
                fr = friendly.friendly_gmail_setup(
                    "gmail_test", test_record["reason"] or "the test failed")
                outcome = {"ok": False, "step": "gmail_test",
                           "message": fr["message"], "details": fr["details"],
                           "at": test_record["at"]}
    except Exception as exc:  # never let the setup take the server down
        fr = friendly.friendly_gmail_setup(step_tag, str(exc)[:200], force_raw=True)
        outcome = {"ok": False, "step": step_tag,
                   "message": fr["message"], "details": fr["details"],
                   "at": now()}
    record = outcome
    payload = {"gmail_setup": record}
    if test_record is not None:
        payload["gmail_test"] = test_record
    try:
        state.update_state(**payload)
    except OSError as exc:
        print("[gmail-setup] could not persist the result: {}".format(exc))
    activity.log_event("action", name="gmail_setup", ok=record["ok"], step=record["step"],
                       reason=None if record["ok"] else
                       _log_reason(record.get("message") or record.get("line")))
    with _GMAIL_SETUP_LOCK:
        _GMAIL_SETUP["running"] = False
        _GMAIL_SETUP["step"] = ""


def _profile_email_external():
    """The profile's identity.email_external — the address external job sites and
    account sign-ups use, so the one their verification codes arrive at (the
    profile template's own words) and the one the connected Gmail must match.
    Empty when the profile is missing or the field is unset — nothing is invented
    about the user."""
    profile = profile_io.load_profile() or {}
    return str(((profile.get("identity") or {}).get("email_external")) or "").strip()


def schedule_context():
    ctx = base_context("schedule")
    status, st = state.compute_status()

    # The saved settings — app_state's mirror (run_config.txt holds the engine's
    # own copy of MODE / MAX_APPLIES_PER_RUN; the time lives in the plists). The
    # EFFECTIVE time comes from ONE helper: off-step minutes snap to :00, so the
    # selects, the status line, Activate and a reinstall all agree.
    run_time = effective_run_time(st.get("schedule_run_time", "05:01"))
    ctx["run_time"] = run_time
    run_hour, run_minute = run_time.split(":")
    ctx["run_hour"] = run_hour
    ctx["run_minute"] = run_minute
    ctx["run_minutes"] = list(_SCHEDULE_MINUTES)
    ctx["hours"] = ["{:02d}".format(h) for h in range(24)]
    ctx["max_applies"] = st.get("schedule_max_applies", 3)
    ctx["mode"] = st.get("schedule_mode", "prepare")

    # 5.1: installed / off, gated by the SAME three truths as Home (no second rule).
    ctx["schedule_installed"] = bool(status["schedule_installed"])
    ctx["schedule_verified"] = (ctx["schedule_installed"]
                                and actions.schedule_verdict(run_time)["ok"])
    ctx["wake"] = actions.keep_awake_status() if ctx["schedule_installed"] else {}
    ctx["wake_mismatch"] = actions.wake_mismatch(ctx["wake"], run_time)
    ctx["truths"] = _readiness_three(status)
    ctx["can_activate"] = all(t["done"] for t in ctx["truths"])
    ctx["activate_live"] = (daily.live_approval(run_time, ctx["max_applies"], True)
                            if not ctx["schedule_installed"] and actions.run_config_mode() == "live"
                            else None)
    ctx["missing_hints"] = list(dict.fromkeys(
        t["hint"] for t in ctx["truths"] if not t["done"]
    ))

    # 5.2 (second follow-up): "connected" = the read-only token exists where
    # gmail_connect puts it (the user's data-root copy); the reader = the round's
    # own MAIL_READY test; the last test's verdict {ok, reason, address, at} is
    # stored in app_state. WHICH Gmail (owner: "how did it know it was my Gmail?"):
    # the connected address comes from the test's one getProfile read; the page
    # compares it (case-insensitive) with the profile's identity.email_external —
    # MISMATCH → "Check your Gmail" + the mismatch message + the setup button.
    ctx["gmail_connected"] = os.path.isfile(paths.shadow("claude_applicator/inbox_reader/token.json"))
    reader = actions.gmail_reader_status()
    stored_test = st.get("gmail_test") or {}
    stored_setup = st.get("gmail_setup")
    with _GMAIL_SETUP_LOCK:
        gmail_running = _GMAIL_SETUP["running"]
        gmail_step = _GMAIL_SETUP["step"]
    ctx["gmail_setup_running"] = gmail_running
    ctx["gmail_setup_step"] = _GMAIL_SETUP_STEPS.get(gmail_step, "")
    ctx["gmail_setup"] = None if gmail_running else stored_setup
    gmail_address = str(stored_test.get("address") or "").strip()
    profile_email = _profile_email_external()
    ctx["gmail_address"] = gmail_address
    ctx["profile_email"] = profile_email
    gmail_mismatch = bool(stored_test.get("ok") and gmail_address and profile_email
                          and gmail_address.lower() != profile_email.lower())
    ctx["gmail_mismatch"] = gmail_mismatch
    test_failed = bool(stored_test) and not stored_test.get("ok")
    ctx["gmail_ready"] = bool(ctx["gmail_connected"] and reader["ready"]
                              and not test_failed and not gmail_mismatch)
    # A stored end message must agree with the state NOW (owner, 2026-12-11): a green
    # "Gmail is ready" from an old setup is hidden once Gmail is no longer ready (e.g.
    # the sign-in files were removed), and an old failure is hidden once it is ready.
    if ctx["gmail_setup"] and bool(ctx["gmail_setup"].get("ok")) != ctx["gmail_ready"]:
        ctx["gmail_setup"] = None
    # MAILRUN-001: connected is not the same as checking. The card says On only when the
    # round's own switch is on; the "now turn it on" end message goes once it is.
    ctx["mail_check"] = mail_check.summary(ready=ctx["gmail_ready"])
    ctx["mail_label"] = (profile_io.load_profile() or {}).get("mail_label") or "Job Applications"
    if ctx["mail_check"]["state"] == "on" and (ctx["gmail_setup"] or {}).get("ok"):
        ctx["gmail_setup"] = None
    # ONE hint for the FIRST missing piece / the last failure (the not-set-up body).
    # ERRORS-001: a raw test reason (a library error) becomes the short plain
    # sentence; a plain one keeps the existing wording (friendly_gmail_failed_hint).
    if not ctx["gmail_connected"]:
        hint = "Gmail is not connected"
    elif reader["reason"] in ("missing_env", "broken_import"):
        hint = "The email reader is not installed"
    elif reader["reason"] == "missing_token":
        hint = "The email reader has no Gmail permission"
    else:
        hint = friendly.friendly_gmail_failed_hint(stored_test.get("reason"))
    ctx["gmail_hint"] = hint
    # 5.5: advice, not a block — before connecting, when the profile email is set
    # but is not a Gmail address (Google Workspace custom domains may still work).
    domain = profile_email.rsplit("@", 1)[1].lower() if "@" in profile_email else ""
    ctx["gmail_advice"] = bool(profile_email and domain not in ("gmail.com", "googlemail.com"))

    # 5.3: which AI writes AND sorts the mail — the same short name + logo as Home's
    # run details (ONE _ai_badge mapping, now three places).
    brain_id, _model, _option = llm.application_brain()
    ctx["gmail_badge"] = _ai_badge(brain_id)
    ctx["writer_badge"] = _ai_badge(brain_id)
    with _WRITER_TEST_LOCK:
        ctx["writer_running"] = _WRITER_TEST["running"]
    ctx["writer_test"] = st.get("writer_test")
    # ERRORS-001: the writer test's failure line is ONE plain sentence (the saved
    # AI's own provider mapping — key rejected / timeout / no credit …), the raw
    # reason only in the Details block below it.
    ctx["writer_error"] = None
    writer_test = ctx["writer_test"]
    if writer_test and writer_test.get("status") == "error":
        raw_reason = str(writer_test.get("reason") or "").strip()
        fr = friendly.friendly_error(
            _ai_badge(brain_id)["name"], raw_reason or "the writer did not answer",
            action="writing with")
        ctx["writer_error"] = fr
    ctx["writer_line_class"], ctx["writer_line_text"] = _writer_line(
        ctx["writer_test"], ctx["writer_running"])

    ctx["test_mode"] = actions.test_mode()
    ctx.update(flash_pop("schedule"))
    return ctx


@app.get("/schedule")
async def schedule_page(request: Request):
    return render(request, "schedule.html", schedule_context())


@app.post("/schedule/settings")
async def schedule_settings(request: Request):
    """5.8 auto-save: every control on the settings card posts here. The page's JS
    sends the form as a fetch (Accept: application/json → a small JSON answer and a
    little "Saved" next to the changed field); without JS the same form posts
    plainly and comes back as a 303 with a flash. Writes run_config.txt (the engine
    reads MODE and MAX_APPLIES_PER_RUN FRESH at the start of every round, so those
    two need no reinstall) and app_state's mirror. A TIME change while the schedule
    is installed re-renders and re-installs in the SAME request — launchd fires at
    the time in the plist."""
    _status, st = state.compute_status()
    form = await request.form()
    errors = []

    hour = (form.get("run_hour") or "").strip()
    minute = (form.get("run_minute") or "").strip()
    raw_time = "{}:{}".format(hour, minute)
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", raw_time):
        errors.append("Pick a run time (an hour and a minute).")
        raw_time = str(st.get("schedule_run_time", "05:01"))
    # The select only offers 00/15/30/45 — a hand POST with an off-step minute snaps
    # to :00 through the SAME helper the page displays with, and the snapped time is
    # what gets saved (the page never shows one time and installs another).
    hh_mm = effective_run_time(raw_time)
    mode = (form.get("mode") or "prepare").strip()
    if mode not in ("prepare", "live"):
        errors.append("Mode must be either prepare or live.")
        mode = str(st.get("schedule_mode", "prepare"))
    try:
        max_applies = int((form.get("max_applies") or "").strip())
    except ValueError:
        errors.append("Applications per run must be a whole number.")
        max_applies = int(st.get("schedule_max_applies", 3) or 3)
    # Owner 5.5: at most 10. The select offers 1–10; the server clamps — a hand
    # POST never writes anything outside that range.
    max_applies = max(1, min(10, max_applies))

    # Each worker re-reads run_config.txt. In particular, changing Prepare to
    # Live mid-round must never turn a previously approved rehearsal into sends.
    changed = (mode != st["schedule_mode"] or max_applies != st["schedule_max_applies"])
    if changed:
        running_job = jobs.status()
        if live.round_busy() or (running_job["running"] and
                                running_job["name"] in ("daily_run", "test_run")):
            errors.append("Wait until this run finishes to change the mode or application limit.")

    # LIVE-CONFIRM: turning on Live saves nothing until the user has confirmed exactly these
    # settings in the dialog; a request without the token, or with an old one, is refused.
    confirm = None
    if not errors and mode == "live" and actions.run_config_mode() != "live":
        approval = daily.live_approval(hh_mm, max_applies, _status["schedule_installed"])
        if not daily.live_approved(form.get("live_token"), approval):
            confirm = approval
            if form.get("live_token"):
                errors.append("Something changed. Look at the settings again.")

    # SCHED-001: "Saved" means installed and checked. The time goes first (it can fail and is
    # put back); only then the settings file, read back from disk; only then the page's copy.
    reinstalled = unproven = False
    if not errors and not confirm:
        previous_time = str(st.get("schedule_run_time", "05:01"))
        # Reinstall when the EFFECTIVE time changes: this also catches a stored
        # off-grid time (05:01) converging onto the grid (05:00) — launchd fires at
        # the plist's time, so a saved 05:01 must re-render + re-install at 05:00
        # even when the owner only came here to change the mode.
        if _status["schedule_installed"] and hh_mm != previous_time:
            old = actions.installed_run_time() or effective_run_time(previous_time)
            res = actions.apply_schedule(hh_mm, old)
            reinstalled = res["ok"]
            if res["ok"]:
                state.update_state(schedule_run_time=hh_mm)
            elif res["restored"]:
                errors.append("The new time was not saved. Your daily run is still at {}.".format(old))
            else:
                unproven = True
                errors.append("The new time was not saved, and we could not check the daily run. "
                              "Press Repair.")
            if not res["ok"]:
                activity.log_event("action", name="schedule_install", ok=False, run_time=hh_mm,
                                   restored=res["restored"], reason=_log_reason(res["details"]))
    if not errors and not confirm:
        try:
            actions.update_run_config(mode, max_applies)
            written = actions.run_config_has({"MODE": mode, "MAX_APPLIES_PER_RUN": max_applies})
        except OSError:
            written = False
        if written:
            state.update_state(schedule_run_time=hh_mm, schedule_max_applies=max_applies,
                               schedule_mode=mode)
        else:
            errors.append("The settings could not be saved. Try again.")
    activity.log_event("action", name="schedule_settings", ok=not errors and not confirm,
                       run_time=hh_mm, max_applies=max_applies, mode=mode, reinstalled=reinstalled,
                       reason=_log_reason("; ".join(errors)) if errors else None)

    if "application/json" in (request.headers.get("accept") or ""):
        if unproven:                    # the page reloads and shows Repair with this message
            flash("schedule", settings_errors=errors)
        now = state.load_state()
        hour, minute = effective_run_time(now.get("schedule_run_time", "05:01")).split(":")
        return JSONResponse({
            "ok": not errors and not confirm, "errors": errors, "reinstalled": reinstalled, "reload": unproven,
            "confirm": confirm,
            "wake": reinstalled and actions.wake_mismatch(actions.keep_awake_status(), hh_mm),
            "effective": {"run_hour": hour, "run_minute": minute,
                          "max_applies": str(now.get("schedule_max_applies", 3)),
                          "mode": now.get("schedule_mode", "prepare")}})
    if confirm:
        confirm = dict(confirm, fields={"run_hour": hh_mm[:2], "run_minute": hh_mm[3:],
                                        "max_applies": max_applies, "mode": "live"})
    flash("schedule", settings_saved=not errors and not confirm, settings_errors=errors or None,
          live_confirm=confirm)
    return redirect("schedule_page")


@app.post("/schedule/activate")
async def schedule_activate(request: Request):
    """5.1 "Activate": install the daily schedule with the settings saved on the
    page (render the plists, then the guarded install). The server re-checks the
    three truths — a disabled button on the page is not a gate by itself."""
    status, st = state.compute_status()
    missing = [t["hint"] for t in _readiness_three(status) if not t["done"]]
    if missing:
        unique = list(dict.fromkeys(missing))
        activity.log_event("action", name="schedule_activate", ok=False,
                           reason="readiness", missing="; ".join(unique)[:200])
        flash("schedule", activate_result={
            "ok": False,
            "message": "Finish these first: " + ", ".join(unique) + ".",
        })
        return redirect("schedule_page")
    run_time = effective_run_time(st.get("schedule_run_time", "05:01"))
    repair = bool(status["schedule_installed"])
    if not repair and actions.run_config_mode() == "live":
        # LIVE-CONFIRM: from now on this sends every day, so ask here as well.
        approval = daily.live_approval(run_time, st.get("schedule_max_applies", 3), True)
        if not daily.live_approved((await request.form()).get("live_token"), approval):
            activity.log_event("action", name="schedule_activate", ok=False, reason="live not confirmed")
            flash("schedule", activate_result={
                "ok": False, "message": "Not turned on. Look at the Live settings and confirm them."})
            return redirect("schedule_page")
    res = actions.apply_schedule(run_time)
    ok = res["ok"]
    state.update_state(schedule_installed=ok, schedule_loaded_jobapply=ok)
    if ok:
        state.update_state(schedule_run_time=run_time)
    activity.log_event("action", name="schedule_activate", ok=ok, run_time=run_time, repair=repair,
                       reason=None if ok else _log_reason(res["details"]))
    if ok:
        flash("schedule", activate_result={"ok": True, "message": ""})
    else:
        # ERRORS-001: ONE plain sentence + the raw install output only in Details
        # (scrubbed + capped) — never "one or more install steps failed" on a page.
        fr = friendly.friendly_schedule_error(res["details"], kind="repair" if repair else "activate")
        flash("schedule", activate_result={"ok": False, "message": fr["message"],
                                           "details": fr["details"]})
    return redirect("schedule_page")


@app.post("/schedule/turn-off")
async def schedule_turn_off(request: Request):
    """5.1 "Turn off": the guarded uninstall — boot the daily-run agent and the
    health watchdog out of launchd and remove this checkout's plists. The old
    pause/resume is gone: the owner's plan has only installed / off."""
    result = actions.uninstall_schedule()
    if not result.get("ok"):
        # ERRORS-001: the uninstaller's step lines ("one or more install steps failed —
        # see output above") never show on the page — the ONE plain sentence + Details.
        raw = "\n".join(part for part in (result.get("stdout"), result.get("stderr"),
                                           result.get("message")) if part).strip()
        fr = friendly.friendly_schedule_error(raw, kind="turnoff")
        result = {"ok": False, "message": fr["message"], "details": fr["details"]}
    activity.log_event("action", name="schedule_turn_off", ok=bool(result.get("ok")),
                       reason=None if result.get("ok") else
                       _log_reason(result.get("details") or result.get("message")))
    flash("schedule", turnoff_result=result)
    return redirect("schedule_page")


@app.post("/schedule/mail-check")
async def schedule_mail_check(request: Request):
    """MAILRUN-001: the email check's on/off switch (MAIL_STEPS in run_config.txt)."""
    on = (await request.form()).get("mail_check") == "on"
    mail_check.switch(on)
    activity.log_event("action", name="mail_check_switch", ok=True, on=on)
    return redirect("schedule_page")


@app.post("/schedule/gmail-setup")
async def schedule_gmail_setup(request: Request):
    """ONE click for the whole Gmail chain (owner, step-2 second follow-up). Gmail
    NOT connected → this starts the EXISTING consent flow (the same subprocess the
    onboarding door uses; the browser opens for the Google sign-in) AND the SAME
    background run then waits for the tokens (poll every 2 s, up to 10 minutes) and
    continues with the reader install + ONE read-only test — no second click.
    Connected → the steps run straight away in ONE background thread (writer-test
    pattern). A second click while a setup runs is refused (one run at a time)."""
    connected = os.path.isfile(paths.shadow("claude_applicator/inbox_reader/token.json"))
    started = _gmail_setup_start(wait_for_signin=not connected)
    if started and not connected:
        _start_gmail_connect()
    activity.log_event("action", name="gmail_setup_start", ok=True,
                       already_running=not started, waiting_signin=not connected)
    return redirect("schedule_page")


@app.get("/schedule/gmail-setup")
async def schedule_gmail_setup_status():
    """The Gmail-setup poller (every 3 s, only while running): the running flag, the
    current step tag and the stored last result (null until a first setup ended)."""
    with _GMAIL_SETUP_LOCK:
        running = _GMAIL_SETUP["running"]
        step = _GMAIL_SETUP["step"]
    return JSONResponse({"running": running, "step": step,
                         "result": state.load_state().get("gmail_setup")})


@app.post("/schedule/writer-test")
async def schedule_writer_test(request: Request):
    """5.3 "Test the writer": starts ONE background writer call (a second click
    while one runs is refused — the page already shows "Writing…") and comes
    straight back; the page's 3 s poller follows GET /schedule/writer-test until
    it is done."""
    started = _writer_test_start()
    activity.log_event("action", name="writer_test_start", ok=True,
                       already_running=not started)
    return redirect("schedule_page")


@app.get("/schedule/writer-test")
async def schedule_writer_status():
    """The writer-test poller (every 3 s, only while running): the running flag +
    the stored last result (null until a first test finished)."""
    with _WRITER_TEST_LOCK:
        running = _WRITER_TEST["running"]
    return JSONResponse({"running": running, "result": state.load_state().get("writer_test")})


# ------------------------------------------------------------------------------
# DOCUMENTS — the Profile group's "Background" tab (PAGES-001 2.3, owner plan
# 2026-12-10): "This is used to answer the questions job applications ask about you."
# The answer bank is filled from a selected CV ("Fill from my CV", the ONEAI-001
# worker_lib text job with the saved AI) and/or the free-text "from your own memory"
# input ("Build my answer bank"); the editor + Save are unchanged (a finished job
# fills the editor; the files on disk change only through Save). The CV pool MOVED to
# the CVs tab (GET /profile — the group landing), and the AI CV build button/route is
# hidden (CV-001 replaces it; jobs.start_cv_generate_job stays in place). CV upload
# validation itself (_save_cv_upload and friends) lives just above the PROFILE
# section; the CVs tab's forms reuse these routes with back=cvs.
# ------------------------------------------------------------------------------

def documents_context(banner=None, show_home_link=False, stop_banner=None):
    # NAV-001: /documents is the "Background" tab of the Profile group — the sidebar
    # highlights "Profile" (active), the tab row shows where you are (subtab).
    ctx = base_context("profile")
    ctx["subtab"] = "background"
    ctx["stop_banner"] = stop_banner
    st = state.load_state()
    ctx["raw_background"] = st.get("raw_background", "")
    profile = profile_io.load_profile()
    ctx["profile_ready"] = profile is not None
    ctx["default_resume"] = ((profile or {}).get("resume_file") or "").strip()

    qa_bank_exists = os.path.isfile(paths.QA_BANK_MD)
    saved_content = ""
    if qa_bank_exists:
        with open(paths.QA_BANK_MD, encoding="utf-8") as fh:
            saved_content = fh.read()

    job_status = jobs.status()
    job = jobs.current_job()
    editor_initial = saved_content
    if job and job.get("name") == "answer_bank" and job.get("status") == "done" and job.get("ok"):
        # A completed regeneration supersedes the saved file in the editor — the file on
        # disk itself is untouched until "Save answer bank" is pressed (see the route).
        editor_initial = jobs.read_log_full(job.get("log_path")) or saved_content

    ctx["qa_bank_exists"] = qa_bank_exists
    ctx["qa_bank_editor_initial"] = editor_initial
    # PAGES-001 2.3: the Fill-from-CV row names THE saved AI (no picker — ONEAI-001);
    # the select reads the same CV pool the CVs tab manages.
    ctx["ai_badge"] = _saved_ai_badge()
    ctx["cv_pdfs"] = state.cv_pdfs()
    ctx["job_status"] = job_status
    ctx["banner"] = banner
    ctx["show_home_link"] = show_home_link
    return ctx


@app.get("/documents")
async def documents_page(request: Request):
    flashed = flash_pop("documents")
    return render(request, "documents.html", documents_context(
        banner=flashed.get("banner"), show_home_link=bool(flashed.get("show_home_link")),
        stop_banner=flashed.get("stop_banner"),
    ))


def _documents_redirect(banner, show_home_link=False):
    flash("documents", banner=banner, show_home_link=show_home_link)
    return redirect("documents")


@app.post("/documents/background")
async def documents_save_background(request: Request):
    form = await request.form()
    state.update_state(raw_background=form.get("raw_background", ""))
    return _documents_redirect({"ok": True, "message": "Draft text saved."})


@app.post("/documents/answer-bank/from-cv")
async def documents_answer_bank_from_cv(request: Request):
    """Background's "Fill from my CV" (PAGES-001 2.3): the selected pool PDF's text —
    read locally by jobs.start_answer_bank_job, no AI picker — becomes the answer
    bank's source. Refusals come back as the plain ERRORS-001 sentences (no AI saved,
    a PDF with no readable text). This replaces the old "Use this CV's text" append
    button: one AI call now does what copy-paste-then-generate did."""
    form = await request.form()
    filename = (form.get("cv_filename") or "").strip()
    if filename not in state.cv_pdfs():
        activity.log_event("action", name="answer_bank_from_cv", ok=False,
                           reason="invalid or missing filename")
        return _documents_redirect({"ok": False, "message": "That file isn't in the CV pool anymore — refresh and try again."})
    ok, err = jobs.start_answer_bank_job(None, cv_pdf_path=os.path.join(paths.CV_DATA_DIR, filename))
    activity.log_event("action", name="answer_bank_from_cv", ok=ok,
                       reason=None if ok else _log_reason(err))
    return _documents_redirect({"ok": False, "message": err} if err else None)


@app.post("/documents/answer-bank/generate")
async def documents_answer_bank_generate(request: Request):
    form = await request.form()
    raw_background = form.get("raw_background", "")
    state.update_state(raw_background=raw_background)  # persist whatever was typed either way
    ok, err = jobs.start_answer_bank_job(raw_background)
    activity.log_event("action", name="answer_bank_generate", ok=ok,
                       reason=None if ok else _log_reason(err))
    return _documents_redirect({"ok": False, "message": err} if err else None)


def _save_answer_bank(content):
    """The one Save of the answer bank (Documents and /setup): both files, one request."""
    os.makedirs(os.path.dirname(paths.QA_BANK_MD), exist_ok=True)
    with open(paths.QA_BANK_MD, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.makedirs(paths.SKILL_DIR, exist_ok=True)
    with open(paths.SKILL_ANSWER_BANK, "w", encoding="utf-8") as fh:
        fh.write(content)
    # The job that produced this content (if any) is now superseded by the saved
    # file on disk; clear it so a later page view reads qa_bank.md, not stale output.
    job = jobs.current_job()
    if job and job.get("name") == "answer_bank":
        state.update_state(job=None)
    state.update_state(setup_answer_draft="")


@app.post("/documents/answer-bank/save")
async def documents_answer_bank_save(request: Request):
    form = await request.form()
    content = form.get("qa_bank_editor", "")
    if not content.strip():
        return _documents_redirect({"ok": False, "message": "Nothing to save — the editor is empty."})

    _save_answer_bank(content)

    return _documents_redirect({"ok": True, "message": "Answer bank saved."}, show_home_link=True)


@app.get("/documents/answer-bank/result")
async def documents_answer_bank_result():
    job = jobs.current_job()
    text = ""
    if job and job.get("name") == "answer_bank":
        text = jobs.read_log_full(job.get("log_path"))
    return {"text": text}


@app.post("/documents/cv/upload")
async def documents_cv_upload(request: Request):
    form = await request.form()
    upload = await _save_cv_upload(form.get("cv_pdf"))
    if (form.get("back") or "").strip() == "cvs":
        # PAGES-001 2.1: the CVs tab posts here (back=cvs) — the pool's ONE upload
        # lives on that tab now, so the banner goes back there.
        flash("cvs", cv_banner={"ok": upload["ok"], "message": upload["message"]})
        return redirect("profile")
    return _documents_redirect({"ok": upload["ok"], "message": upload["message"]}, show_home_link=upload["ok"])


@app.post("/documents/cv/use-default")
async def documents_cv_use_default(request: Request):
    form = await request.form()
    filename = (form.get("filename") or "").strip()
    if filename not in state.cv_pdfs():
        return _documents_redirect({"ok": False, "message": "That file isn't in the CV pool anymore — refresh and try again."})

    profile = profile_io.load_profile()
    if profile is None:
        return _documents_redirect({"ok": False, "message": "No profile yet — fill in the Profile page first."})

    resume_path = "data/{}".format(filename)
    profile["resume_file"] = resume_path
    filled = 0
    for q in (profile.get("job_search") or {}).get("search_queries") or []:
        current = (q.get("resume") or "").strip()
        if not current or "CHANGEME" in current:
            q["resume"] = resume_path
            filled += 1
    profile_io.save_profile_yaml(profile)

    message = "{} is now the default resume{}.".format(
        filename, " (also used by {} job search{})".format(filled, "" if filled == 1 else "es") if filled else "")
    if (form.get("back") or "").strip() == "cvs":
        # The CVs tab's "Set as default" reuses this route (PAGES-001 2.1).
        flash("cvs", cv_banner={"ok": True, "message": message})
        return redirect("profile")
    return _documents_redirect({"ok": True, "message": message})


@app.get("/jobs/status")
async def jobs_status():
    return JSONResponse(jobs.status())


# STREAM-001 Stage B1: the Home "Live run" card's poller. Same access rule as
# /jobs/status (the session gate covers it; the activity log skips it). The poller
# builds the query by hand, so the params are validated here instead of typed: `after`
# must be an int >= 0 and `run` must look like a run timestamp — anything else is
# dropped, and a dropped `after` makes lib/live.read() start over at the tail (the
# first fetch of a page load sends neither and gets exactly that).
_RUN_TS_RE = re.compile(r"^\d{8}_\d{6}$")


@app.get("/runs/live")
async def runs_live(request: Request):
    try:
        after = int(request.query_params.get("after"))
        if after < 0:
            after = None
    except (TypeError, ValueError):
        after = None
    run = request.query_params.get("run") or ""
    if not _RUN_TS_RE.match(run):
        run = None
    return JSONResponse(live.read(after=after, run=run))


@app.get("/prereqs")
async def prereqs():
    """Live prerequisite probe, polled by pages that are waiting for the user to install
    something (e.g. the Chrome invite on the Connections page) so they can unlock
    themselves the moment it appears — both checks are cheap filesystem/PATH lookups."""
    return JSONResponse({
        "chrome": state.chrome_installed(),
        "claude": state.claude_cli_path() is not None,
    })


# ------------------------------------------------------------------------------
# DASHBOARD — read-only view of claude_applicator/applications.db. Never writes to the
# DB; opened in SQLite read-only URI mode so a bug here can't corrupt real application
# history.
# ------------------------------------------------------------------------------

# PAGES-001 step 5 (2026-12-10, owner answer 4): the applications list is filterable —
# date, status, company and mode. The filters travel in the URL (the page's form is a
# plain GET), so back / refresh / a bookmark keep them; every unknown query value falls
# back to its default silently. "Status" is the OUTCOME column — the later real-world
# result (the status column itself only ever holds 'applied' / 'prepared', which is
# what the "Mode" filter reads: Prepared = ready to send, Submitted = sent).

# "Last 7 / 30 days" uses the same convention as the "this week" stat (a rolling
# window against date('now')), so a filtered list and the stat card never disagree.
# The timestamps are UTC text 'YYYY-MM-DD HH:MM:SS', so date() compares them right.
_DASH_DATE_CLAUSES = {
    "today": "date(COALESCE(applied_at, status_updated_at)) = date('now')",
    "7d": "date(COALESCE(applied_at, status_updated_at)) >= date('now', '-7 days')",
    "30d": "date(COALESCE(applied_at, status_updated_at)) >= date('now', '-30 days')",
}
# Mode = the status COLUMN (the DB stores only 'applied' / 'prepared'; both clauses
# are fixed strings — user input never reaches the SQL as text).
_DASH_MODE_CLAUSES = {
    "prepared": "status = 'prepared'",
    "submitted": "status = 'applied'",
    "discarded": "status = 'discarded'",
}
# ANY-USER-001 C4: a job the user discarded never counts and only shows when asked for.
_DASH_NOT_DISCARDED = "status != 'discarded'"
_DASH_LIMIT_DEFAULT = 50
_DASH_LIMIT_MAX = 500

# Outcome value -> plain words for the status filter (the F-4 rollup vocabulary from
# the engine's schema). Anything newer than this table still shows readable —
# underscores become spaces, first letter capitalised.
_DASH_OUTCOME_WORDS = {
    "no_response": "No answer yet",
    "acknowledged": "Acknowledged",
    "assessment": "Assessment",
    "invited": "Invited",
    "interviewing": "Interviewing",
    "rejected": "Rejected",
    "offer": "Offer",
    "withdrawn": "Withdrawn",
}


def _outcome_word(value):
    """An outcome value in the words the filter dropdown shows."""
    known = _DASH_OUTCOME_WORDS.get(value)
    if known:
        return known
    return (value or "").replace("_", " ").strip().capitalize()


def _dashboard_filters(params):
    """The request's query params -> the filter dict, every unknown value silently
    back at its default (a stale or hand-edited URL never shows an error). The
    status value is only checked against the fixed words here; the outcome values
    are validated against this user's DB in _dashboard_rows()."""
    try:
        limit = int(params.get("limit") or "")
    except ValueError:
        limit = _DASH_LIMIT_DEFAULT
    date = params.get("date") or "any"
    mode = params.get("mode") or "any"
    return {
        # Unknown date/mode words go back to 'Any' HERE, so the template renders
        # the default as selected and the query builds no clause for them.
        "date": date if date in _DASH_DATE_CLAUSES else "any",
        "status": params.get("status") or "any",
        "company": (params.get("company") or "").strip(),
        "mode": mode if mode in _DASH_MODE_CLAUSES else "any",
        "limit": max(_DASH_LIMIT_DEFAULT, min(limit, _DASH_LIMIT_MAX)),
    }


def _dashboard_filters_active(filters):
    """True when any filter differs from its default — the only case where the page
    shows 'Clear filters' and the two-number count."""
    return bool(filters["date"] != "any" or filters["status"] != "any"
                or filters["mode"] != "any" or filters["company"])


def _dashboard_query(filters, limit=None):
    """The active filters as one URL query ('?a=b&…') — the 'Show 50 more' link
    carries them; '' when nothing needs carrying. urlencode() keeps a company like
    'A&B' a correct link."""
    pairs = []
    if filters["date"] != "any":
        pairs.append(("date", filters["date"]))
    if filters["status"] != "any":
        pairs.append(("status", filters["status"]))
    if filters["company"]:
        pairs.append(("company", filters["company"]))
    if filters["mode"] != "any":
        pairs.append(("mode", filters["mode"]))
    shown_limit = filters["limit"] if limit is None else limit
    if shown_limit != _DASH_LIMIT_DEFAULT:
        pairs.append(("limit", str(shown_limit)))
    return "?" + urlencode(pairs) if pairs else ""


def _dashboard_like_pattern(company):
    """A literal contains-pattern for LIKE: %, _ and the escape character itself
    lose their wildcard meaning (a company '50%' must never match everything)."""
    escaped = company.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"


def _dashboard_rows(filters):
    """Everything the Applications tab reads from the DB, in ONE read-only
    connection: (rows, filtered_total, stats, outcomes).

    filters: the dict from _dashboard_filters(). Its status value is trusted only
    after a check against the outcomes that actually exist here (an unknown one
    goes back to 'Any'). Filtering is SQL with bound parameters — user input is
    never string-formatted into a query; the date/mode clauses are fixed strings
    from the whitelists above. The stats stay over ALL rows (the cards are not
    filtered). No hard LIMIT any more: the route shows `limit` rows and offers
    'Show 50 more' while rows remain (capped at 500)."""
    con = sqlite3.connect("file:{}?mode=ro".format(paths.APPLICATIONS_DB), uri=True)
    con.row_factory = sqlite3.Row
    try:
        outcome_values = [r[0] for r in con.execute(
            "SELECT DISTINCT outcome FROM applications "
            "WHERE outcome IS NOT NULL AND TRIM(outcome) != '' ORDER BY outcome"
        )]
        if (filters["status"] not in ("any", "waiting")
                and filters["status"] not in outcome_values):
            filters["status"] = "any"

        where, params = [], []
        date_clause = _DASH_DATE_CLAUSES.get(filters["date"])
        if date_clause:
            where.append(date_clause)
        if filters["status"] == "waiting":
            where.append("COALESCE(outcome, '') = ''")
        elif filters["status"] != "any":
            where.append("outcome = ?")
            params.append(filters["status"])
        if filters["company"]:
            where.append("COALESCE(company, '') LIKE ? ESCAPE '\\'")
            params.append(_dashboard_like_pattern(filters["company"]))
        mode_clause = _DASH_MODE_CLAUSES.get(filters["mode"])
        if mode_clause:
            where.append(mode_clause)
        if filters["mode"] != "discarded":
            where.append(_DASH_NOT_DISCARDED)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        cur = con.execute(
            "SELECT job_id, company, title, status, outcome, apply_email, applied_at, "
            "status_updated_at, worker, model, "
            # A stamped row without a host is an Easy Apply; a row from before stamping
            # (worker empty) shows nothing — its system is unknown, not LinkedIn.
            "CASE WHEN COALESCE(ats_host, '') != '' THEN ats_host "
            "     WHEN COALESCE(worker, '') != '' THEN 'LinkedIn' "
            "     ELSE '' END AS system "
            "FROM applications" + where_sql + " ORDER BY status_updated_at DESC LIMIT ?",
            params + [filters["limit"]],
        )
        rows = [dict(r) for r in cur.fetchall()]
        filtered_total = con.execute(
            "SELECT COUNT(*) FROM applications" + where_sql, params
        ).fetchone()[0]
        for r in rows:
            # Display helpers for the eight-column list (DATA-001): each long value gets a
            # natural second line, so the table never needs a horizontal scroll.
            ts = r.get("applied_at") or r.get("status_updated_at") or ""
            r["ts_date"], r["ts_time"] = ts[:10], ts[11:19]
            local, _, domain = (r.get("apply_email") or "").partition("@")
            # Wrap points (zero-width spaces): a long value breaks after a dot, a slash or an
            # underscore when — and only when — its column is too narrow; never mid-word.
            r["email_local"] = local.replace(".", ".\u200b") + ("@" if domain else "")
            r["email_domain"] = domain
            r["system"] = (r.get("system") or "").replace(".", ".\u200b")
            r["outcome"] = (r.get("outcome") or "").replace("_", "_\u200b")
            r["model"] = (r.get("model") or "").replace("/", "/\u200b")
        total = con.execute(
            "SELECT COUNT(*) FROM applications WHERE " + _DASH_NOT_DISCARDED).fetchone()[0]
        this_week = con.execute(
            "SELECT COUNT(*) FROM applications WHERE " + _DASH_NOT_DISCARDED +
            " AND date(COALESCE(applied_at, status_updated_at)) >= date('now', '-7 days')"
        ).fetchone()[0]
        companies = con.execute(
            "SELECT COUNT(DISTINCT company) FROM applications WHERE company IS NOT NULL "
            "AND company != '' AND " + _DASH_NOT_DISCARDED
        ).fetchone()[0]
    finally:
        con.close()
    stats = {"total": total, "this_week": this_week, "companies": companies}
    outcomes = [{"value": v, "word": _outcome_word(v)} for v in outcome_values]
    return rows, filtered_total, stats, outcomes


# ------------------------------------------------------------------------------
# FEEDBACK — placeholder page for the research/feedback area (salary research for the
# target role + location, suggested search queries, and later what the applications
# themselves teach us). Nothing runs yet; see todo_list.md PROD-010. NAV-001: it is a
# tab of the Application Dashboard group — the sidebar highlights "Application
# Dashboard" (active="dashboard") and the tab row shows which of the three it is.
# ------------------------------------------------------------------------------

@app.get("/feedback")
async def feedback_page(request: Request):
    ctx = base_context("dashboard")
    ctx["subtab"] = "feedback"
    profile = profile_io.load_profile() or {}
    queries = ((profile.get("job_search") or {}).get("search_queries") or [])
    ctx["target_queries"] = [q for q in queries if (q.get("query") or "").strip()][:6]
    ctx["stop_banner"] = flash_pop("feedback").get("stop_banner")
    return render(request, "feedback.html", ctx)


@app.get("/dashboard")
async def dashboard_page(request: Request):
    ctx = base_context("dashboard")
    ctx["subtab"] = "applications"
    # NAV-001: "AI usage" moved to the Connections page (unchanged) — this route no
    # longer passes `usage`. PAGES-001 step 5: the all-time "Engine cost ledger
    # (output/costs.csv)" line moved off too — Connections → AI usage already shows
    # what the AI cost by day / week / month, and the ledger line was engine-speak
    # (file paths on a page); it is gone, with its _costs_total() reader.
    ctx["stop_banner"] = flash_pop("dashboard").get("stop_banner")
    ctx["db_exists"] = state.db_exists()
    ctx["rows"] = []
    ctx["stats"] = {"total": 0, "this_week": 0, "companies": 0}
    ctx["db_error"] = None
    filters = _dashboard_filters(request.query_params)
    ctx["outcomes"] = []
    ctx["filtered_total"] = 0
    ctx["count_shown"] = 0
    ctx["show_more_href"] = None
    if ctx["db_exists"]:
        try:
            rows, filtered_total, stats, outcomes = _dashboard_rows(filters)
            ctx["rows"] = rows
            ctx["filtered_total"] = filtered_total
            # The count line: how many of all applications this view holds — the
            # filtered count, or the page's own count when 50/500 truncates it
            # ('Showing 500 of 520' while 'Show 50 more' pages through the rest).
            ctx["count_shown"] = len(rows) if len(rows) < filtered_total else filtered_total
            ctx["stats"] = stats
            ctx["outcomes"] = outcomes
            # 'Show 50 more' (limit + 50, capped at 500) only while rows are left
            # that the cap still allows to be shown.
            if filtered_total > len(rows) and filters["limit"] < _DASH_LIMIT_MAX:
                ctx["show_more_href"] = "/dashboard" + _dashboard_query(
                    filters,
                    min(filters["limit"] + _DASH_LIMIT_DEFAULT, _DASH_LIMIT_MAX),
                )
        except sqlite3.Error as exc:
            # ERRORS-001: one plain sentence; the raw sqlite text only under Details.
            ctx["db_error"] = friendly.friendly_dashboard_error(str(exc))
    ctx["mail_check"] = mail_check.summary()
    ctx["filters"] = filters
    ctx["filters_active"] = _dashboard_filters_active(filters)
    return render(request, "dashboard.html", ctx)


# ------------------------------------------------------------------------------
# DASHBOARD / "Don't apply to" (NAV-001, 2026-12-10): its own page under the
# Application Dashboard tabs. The card moved here from the Profile form (DONTAPPLY-001,
# 2026-12-10) unchanged; the two lists still live in profile.yaml under
# job_search.company_blocklist / job_search.exclude_title_keywords — the engine reads
# them from there, only the UI address changed. One write path: validate_dont_apply()
# and apply_dont_apply() in app/lib/profile_io.py, shared with build_profile()'s
# marker branch.
# ------------------------------------------------------------------------------

def _dont_apply_form_from_post(form):
    """The typed rows shaped like form_from_profile()'s output, so a failed save
    re-renders exactly what was typed (until stays the raw string — the invalid date
    must survive into the re-render, same as the old Profile card did)."""
    return {
        "company_blocklist": [
            {"company": company, "until": until, "reason": reason}
            for company, until, reason in zip(
                form.getlist("bl_company"), form.getlist("bl_until"), form.getlist("bl_reason")
            )
        ],
        "exclude_title_keywords": form.get("exclude_title_keywords") or "",
    }


def _plain_dont_apply_errors(errors):
    """ERRORS-001: the "Don't apply to" rules live in profile_io.validate_dont_apply
    (the one truth); the PAGE wording is mapped here — field-specific, plain (the
    date error tells the shape with an example). profile_io's own messages are
    engine-facing and stay as they are (its file is not this task's)."""
    out = []
    for e in errors:
        m = re.search(r"the date for '(.+)' must be a date \(YYYY-MM-DD\)\.", e)
        if m:
            out.append("Don't apply to: the Until date for '{}' is not a date — "
                       "use a date like 2027-01-31.".format(m.group(1)))
        else:
            out.append(e)
    return out


def _render_step_banner(render_result, ok_message):
    """ERRORS-001: the shared banner for the render step that follows a save (the
    same step the Profile page's friendly banner covers): the plain ok copy, or
    the ONE plain failure sentence with the script's output only in Details
    (scrubbed + capped)."""
    if render_result.get("ok"):
        return {"ok": True, "message": ok_message}
    raw = "\n".join(part for part in (render_result.get("stdout"),
                                       render_result.get("stderr"),
                                       render_result.get("message")) if part).strip()
    return {"ok": False,
            "message": "Saved, but something went wrong finishing setup — fix the "
                       "error below and save again.",
            "details": friendly.cap_details(raw)}


def dont_apply_context(form, errors=None, render_result=None):
    ctx = base_context("dashboard")
    ctx["subtab"] = "dont_apply"
    ctx["form"] = form
    ctx["errors"] = errors or []
    ctx["render_result"] = render_result
    # The page marks blocklist rows whose until date has passed — compare the ISO
    # strings in Jinja (row.until < today), no date parsing in the template.
    ctx["today"] = datetime.now().date().isoformat()
    # The lists are stored WITH profile.yaml — without it there is nothing to save into.
    ctx["needs_profile"] = profile_io.load_profile() is None
    return ctx


@app.get("/dashboard/dont-apply")
async def dont_apply_page(request: Request):
    flashed = flash_pop("dont_apply")
    form = profile_io.form_from_profile(profile_io.load_profile() or {})
    return render(request, "dont_apply.html", dont_apply_context(
        form,
        errors=flashed.get("errors"),
        render_result=flashed.get("render_result"),
    ))


@app.post("/dashboard/dont-apply")
async def dont_apply_save(request: Request):
    form = await request.form()
    existing = profile_io.load_profile()
    if existing is None:
        # Nothing to apply the lists to — they are stored with profile.yaml. Nothing is
        # written; the page explains it (the "Save your Profile first" note, rendered
        # because needs_profile is true). No redirect: nothing happened, so nothing can
        # be re-submitted.
        return render(request, "dont_apply.html",
                      dont_apply_context(_dont_apply_form_from_post(form)))

    errors = _plain_dont_apply_errors(profile_io.validate_dont_apply(form))
    if errors:
        activity.log_event("action", name="dont_apply_save", ok=False,
                           validation_errors=len(errors), reason="validation")
        # A failed validation re-renders straight from the POST, so the typed rows
        # survive (same rule as the Profile save).
        return render(request, "dont_apply.html",
                      dont_apply_context(_dont_apply_form_from_post(form), errors=errors))

    profile = profile_io.apply_dont_apply(existing, form)
    profile_io.save_profile_yaml(profile)
    render_result = actions.render_profile()  # exactly like the Profile save does
    activity.log_event("action", name="dont_apply_save", ok=bool(render_result["ok"]),
                       reason=None if render_result.get("ok") else
                       _log_reason(render_result.get("details") or render_result.get("message")))
    # ERRORS-001: the banner carries the plain sentence; the render script's raw
    # output only in Details (scrubbed + capped).
    flash("dont_apply", render_result=_render_step_banner(render_result,
                                                          "Don't-apply list saved."))
    return redirect("dont_apply_page")


# ------------------------------------------------------------------------------
# JOBS — ANY-USER-001 C4 + C7: the Home page's job blocks, the "Ready for you" and
# "Almost matched" tabs, and the three ways to start ONE job ("Apply to one job",
# "Apply anyway", "Submit for me"). Thin routes: the checks, the words and the data
# live in app/lib (single, ready, decisions, rounds, words). POST -> 303 -> GET; the
# session gate covers these like every other route.
# ------------------------------------------------------------------------------

HIDDEN_JOBS_MAX = 2000


def _hidden_jobs():
    hidden = state.load_state().get("hidden_jobs")
    return [j for j in hidden if isinstance(j, str)] if isinstance(hidden, list) else []


def _almost_jobs():
    rows = decisions.almost(prepared_jobs.taken_ids(), set(_hidden_jobs()))
    for row in rows:
        row["link"] = single.job_link(row)
        row["why"] = words.sentence(words.reason(row["code"]))
        row["when"] = words.when_utc(row["at"])
    return rows


def _home_job_blocks(ctx):
    st = state.load_state()
    ctx["last_run"] = rounds.card(bool(ctx["status"]["schedule_installed"]),
                                  effective_run_time(st["schedule_run_time"]),
                                  live.round_busy())
    ctx["ready_jobs"] = prepared_jobs.jobs()
    ctx["unconfirmed"] = prepared_jobs.unconfirmed()
    ctx["almost_count"] = len(_almost_jobs())
    ctx["apply_mode"] = single.run_mode()
    ctx["apply_blocked"] = single.busy_reason()
    ctx["single_banner"] = single.banner("home")


def _jobs_context(origin):
    ctx = base_context("dashboard")
    ctx["subtab"] = origin
    ctx["blocked"] = single.busy_reason()
    ctx["single_banner"] = single.banner(origin)
    ctx["job_status"] = jobs.status()
    flashed = flash_pop(origin)
    ctx["error"] = flashed.get("error")
    ctx["notice"] = flashed.get("notice")
    ctx["undo"] = flashed.get("undo")
    ctx["stop_banner"] = flashed.get("stop_banner")
    return ctx


@app.get("/dashboard/ready")
async def ready_page(request: Request):
    ctx = _jobs_context("ready")
    ctx["jobs"] = prepared_jobs.jobs()
    ctx["unconfirmed"] = prepared_jobs.unconfirmed()
    return render(request, "ready.html", ctx)


@app.get("/dashboard/almost")
async def almost_page(request: Request):
    ctx = _jobs_context("almost")
    ctx["jobs"] = _almost_jobs()
    ctx["mode"] = single.run_mode()
    return render(request, "almost.html", ctx)


def _started(origin, ok, error, action):
    activity.log_event("action", name=action, ok=ok, reason=_log_reason(error))
    if not ok:
        flash(origin, **({"apply_error": error} if origin == "home" else {"error": error}))
    return redirect(origin)


@app.post("/apply/link")
async def apply_link(request: Request):
    form = await request.form()
    ok, error = single.start_link(form.get("url"), form.get("confirm_live"), "home")
    return _started("home", ok, error, "apply_link")


@app.post("/dashboard/almost/apply")
async def almost_apply(request: Request):
    form = await request.form()
    job_id = form.get("job_id")
    row = next((r for r in _almost_jobs() if r["job_id"] == job_id), None)
    if row is None or not row["link"]:
        ok, error = False, "That job is not on this list any more."
    else:
        ok, error = single.start_link(row["link"], form.get("confirm_live"), "almost",
                                      title=row["title"], company=row["company"])
    return _started("almost", ok, error, "apply_anyway")


@app.post("/dashboard/almost/hide")
async def almost_hide(request: Request):
    form = await request.form()
    job_id = form.get("job_id")
    if any(r["job_id"] == job_id for r in _almost_jobs()):
        state.update_state(hidden_jobs=(_hidden_jobs() + [job_id])[-HIDDEN_JOBS_MAX:])
        flash("almost", notice="Hidden. It will not show here again.")
    else:
        flash("almost", error="That job is not on this list any more.")
    return redirect("almost")


@app.post("/dashboard/ready/submit")
async def ready_submit(request: Request):
    form = await request.form()
    ok, error = single.start_approved(form.get("job_id"), form.get("confirm_live"), form.get("version"))
    return _started("ready", ok, error, "submit_for_me")


async def _ready_change(request, action, done_text, *more):
    """sent / discard / restore: the engine's script writes, this only asks it."""
    form = await request.form()
    job_id = form.get("job_id")
    ok, error = False, "That job is not waiting for you any more."
    if single.valid_job_id(job_id):
        job = jobs.current_job() or {}
        if action in ("confirm", "not-sent") and live.round_busy():
            error = "A run is working right now. Wait for it to finish."
        elif jobs.is_running() and job.get("job_id") == job_id:
            error = "This application is being sent right now. Wait for it to finish."
        else:
            ok = await run_in_threadpool(prepared_jobs.act, action, job_id, *more)
    activity.log_event("action", name="prepared_" + action, ok=ok)
    if not ok:
        flash("ready", error=error)
    elif action == "discard":
        flash("ready", notice=done_text, undo=job_id)
    else:
        flash("ready", notice=done_text)
    return redirect("ready")


@app.post("/dashboard/ready/sent")
async def ready_sent(request: Request):
    return await _ready_change(request, "sent", "Marked as sent. You find it under Applications.")


@app.post("/dashboard/ready/discard")
async def ready_discard(request: Request):
    return await _ready_change(request, "discard", "Discarded. It will not be prepared again.")


@app.post("/dashboard/ready/restore")
async def ready_restore(request: Request):
    return await _ready_change(request, "restore", "Brought back.")


@app.post("/dashboard/ready/answer")
async def ready_answer(request: Request):
    form = await request.form()
    question, answer, number = form.get("question"), form.get("answer"), form.get("number")
    if not isinstance(question, str) or not isinstance(answer, str) or not answer.strip():
        flash("ready", error="Write an answer first.")
        return redirect("ready")
    return await _ready_change(request, "answer", "Saved. Check the application, then send it.",
                               "--question=" + question, "--answer=" + answer,
                               "--number={}".format(number if str(number).isdecimal() else -1))


@app.get("/dashboard/ready/letter")
async def ready_letter(request: Request):
    """A letter one prepared application names; nothing else in that folder is served."""
    job_id, name = request.query_params.get("job_id"), request.query_params.get("name")
    path = prepared_jobs.letter(job_id, name) if single.valid_job_id(job_id) and name else ""
    if not path:
        return PlainTextResponse("That letter is not part of this application.", status_code=404)
    return FileResponse(path, media_type={".pdf": "application/pdf", ".txt": "text/plain"}.get(
        os.path.splitext(path)[1].lower(), "application/octet-stream"))


@app.post("/dashboard/ready/confirm")
async def ready_confirm(request: Request):
    return await _ready_change(request, "confirm", "Marked as sent. You find it under Applications.")


@app.post("/dashboard/ready/not-sent")
async def ready_not_sent(request: Request):
    return await _ready_change(request, "not-sent", "It is back under Ready for you. Nothing is sent "
                                                    "until you press Submit for me.")


# ------------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    # 127.0.0.1 only — this app must never be reachable from the network.
    # Port: 8765 by default; the Electron tower overrides via JOBAPPLY_PORT
    # (app/run_app.sh exports it — plain `bash app/run_app.sh` users never see a change).
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("JOBAPPLY_PORT", "8765")))
