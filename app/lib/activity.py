"""app/lib/activity.py — LOG-001 (owner, 2026-12-11): the per-user APP USAGE LOG.

One JSON line per event, appended to DAILY files `<data root>/logs/app-YYYY-MM-DD.ndjson`
so the owner can see what the app did for his user ("we need logs first for my user Luis
so we know what's happening — the usage within the app itself"). Page visits and button
presses (server.py's request middleware), crashes with their full scrubbed traceback,
job finishes with the failure reason and the plain sentence the user saw, and explicit
outcome events for transitions a bare status code can't tell.

Every line carries: `ts` (local, seconds), `kind`, `level` (info|warn|error), `user`
(the active user's name or null), `app_run` (one id per server process) and `page`
(a human label derived from the request path — Home, Profile, CVs, CV editor, Schedule,
Connections, Dashboard, Don't apply to, Login; unknown → the path itself; null when no
request is in flight). A failed request logs `level: warn` (4xx) or `error` (5xx) and,
for a redirect, `to` — the target PATH only, never its query string.

Retention (the owner wants the history kept for a later admin export): on the first
write of a day (per server process) daily files older than 7 days are GZIPPED into
`<data root>/logs/archive/` — never deleted; the archive itself is pruned only beyond
90 days. `paths.ACTIVITY_FILE` still resolves — it now always names TODAY's file.

Three hard rules keep it safe and readable:
  - NEVER log form values — profile fields are personal data; routes and outcomes only.
    Failure reasons are scrubbed through friendly.scrub_log and capped at 300 chars.
  - Logging must never break the app — every failure here is swallowed.
  - Login mode writes NOTHING (there is no user yet; the data root doesn't exist).

The 4-second poll endpoints are excluded at the middleware (see server.py), so a day's
file stays a short human-readable story, not a firehose.
"""
import contextvars
import datetime
import gzip
import json
import os
import re
import uuid

from . import friendly, paths, users

# Retention: a daily file older than this many days is gzipped into archive/
# (NOT deleted — the owner wants the history for a later admin export); the
# archive itself is pruned only beyond _ARCHIVE_KEEP_DAYS.
_RETENTION_DAYS = 7
_ARCHIVE_KEEP_DAYS = 90

_DAY_FILE_RE = re.compile(r"^app-(\d{4}-\d{2}-\d{2})\.ndjson$")

# One id per server process — every event of one run shares it, so a day's file
# can tell an app restart from a same-run event.
APP_RUN = uuid.uuid4().hex[:12]

# The request path currently being served (set by server.py's middleware, reset
# before the response leaves). Job finalizers and other events fired inside a
# request inherit it, so their lines carry the page the user was on.
_current_path = contextvars.ContextVar("activity_request_path", default=None)

# Human page labels (LOG-001 contract). Order matters: the most specific prefix
# first. "/" matches by equality only — it must stay LAST.
_PAGE_RULES = (
    ("/profile/cv/edit", "CV editor"),
    ("/profile/cv-prefill", "Profile"),
    ("/profile/cv", "CVs"),
    ("/profile", "Profile"),
    ("/documents", "Profile"),
    ("/dashboard/dont-apply", "Don't apply to"),
    ("/dashboard", "Dashboard"),
    ("/feedback", "Dashboard"),
    ("/connections", "Connections"),
    ("/schedule", "Schedule"),
    ("/onboarding", "Onboarding"),
    ("/setup", "Onboarding"),
    ("/privacy", "Connections"),
    ("/login", "Login"),
    ("/login/continue", "Login"),
    ("/users/new", "Login"),
    ("/logout", "Login"),
    ("/checks", "Home"),
    ("/runs/live", "Home"),
    ("/power/keep-awake", "Home"),
    ("/", "Home"),
)

_maintenance_done = set()  # day strings whose archive/prune pass already ran


def page_label(path):
    """The human label for a request path; unknown paths label themselves."""
    path = (path or "").split("?", 1)[0]
    for prefix, label in _PAGE_RULES:
        if path == prefix or (prefix != "/" and path.startswith(prefix)):
            return label
    return path or "app"


def set_request_path(path):
    """The middleware marks the request before the route runs; returns a token for
    reset_request_path. Never raises (a broken marker must not break the request)."""
    try:
        return _current_path.set((path or "").split("?", 1)[0])
    except Exception:
        return None


def reset_request_path(token):
    try:
        if token is not None:
            _current_path.reset(token)
    except Exception:
        pass


def log_event(kind, level="info", **fields):
    """Append ONE event to today's daily file. `level` is info|warn|error; extra
    fields ride along as given, with None-valued extras dropped (callers pass
    `reason=None` on success lines on purpose). Everything is swallowed: a logging
    failure must never break the app, and login mode writes nothing at all."""
    try:
        if users.login_mode():
            return
        event = {
            "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "kind": str(kind),
            # A failed action (ok=False) is at least a warning, so `show_log --errors`
            # shows it (Manager review of LOG-001, 2026-12-11).
            "level": (level if level in ("info", "warn", "error") else "info")
            if not (fields.get("ok") is False and level == "info") else "warn",
            "user": users.active_user(),
            "app_run": APP_RUN,
        }
        page_src = fields.get("path") or _current_path.get()
        # every line carries the envelope, `page` included (null when no request is
        # in flight — a background thread's event)
        event["page"] = page_label(page_src) if page_src else None
        for key, value in fields.items():
            if value is not None:
                event[key] = value
        _write(event)
    except Exception:
        pass


def _write(event):
    today = datetime.date.today().isoformat()
    _maintain(today)
    # MULTI-001: under JOBAPPLY_DATA the dir may not exist yet — page visits are the
    # first thing to touch a fresh data root, so create it on demand.
    os.makedirs(paths.APP_LOG_DIR, exist_ok=True)
    with open(paths.app_log_file(today), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _maintain(today):
    """On the first write of a day (per process): gzip daily files older than
    _RETENTION_DAYS into logs/archive/ (kept — a later admin export reads them),
    and prune archived files beyond _ARCHIVE_KEEP_DAYS. Never raises."""
    if today in _maintenance_done:
        return
    _maintenance_done.add(today)
    try:
        keep_from = (datetime.date.today()
                     - datetime.timedelta(days=_RETENTION_DAYS)).isoformat()
        archive_keep_from = (datetime.date.today()
                             - datetime.timedelta(days=_ARCHIVE_KEEP_DAYS)).isoformat()
        os.makedirs(paths.APP_LOG_ARCHIVE_DIR, exist_ok=True)
        for name in os.listdir(paths.APP_LOG_DIR):
            match = _DAY_FILE_RE.match(name)
            if not match or match.group(1) >= keep_from:
                continue
            src = os.path.join(paths.APP_LOG_DIR, name)
            dst = os.path.join(paths.APP_LOG_ARCHIVE_DIR, name + ".gz")
            tmp = dst + ".tmp"
            with open(src, "rb") as fin, gzip.open(tmp, "wb") as fout:
                while True:
                    chunk = fin.read(65536)
                    if not chunk:
                        break
                    fout.write(chunk)
            os.replace(tmp, dst)
            os.remove(src)
        for name in os.listdir(paths.APP_LOG_ARCHIVE_DIR):
            match = re.match(r"^app-(\d{4}-\d{2}-\d{2})\.ndjson\.gz$", name)
            if match and match.group(1) < archive_keep_from:
                os.remove(os.path.join(paths.APP_LOG_ARCHIVE_DIR, name))
    except Exception:
        pass
