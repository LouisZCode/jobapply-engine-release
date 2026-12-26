"""app/lib/ready.py — the prepared applications (ANY-USER-001 C4).

Reads applications.db READ-ONLY. Every change goes through the engine's
claude_applicator/prepared_actions.py (a subprocess with JOBAPPLY_DATA): the app never
writes SQL."""
import importlib.util
import os
import sqlite3
import subprocess
import sys
from urllib.parse import quote

from . import live, paths, state, words

PREPARED_ACTIONS_PY = os.path.join(paths.ENGINE_DIR, "prepared_actions.py")
TIMEOUT_S = 20


def _query(sql, args=()):
    """Read-only rows as dicts; [] when there is no database or it cannot be read."""
    db = paths.APPLICATIONS_DB
    if not os.path.isfile(db):
        return []
    try:
        con = sqlite3.connect("file:{}?mode=ro".format(quote(os.path.abspath(db))),
                              uri=True, timeout=5)
        try:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(sql, args).fetchall()]
        finally:
            con.close()
    except sqlite3.Error:
        return []


def web_link(url):
    """Only a web address may become a link on a page."""
    url = (url or "").strip()
    return url if url.lower().startswith(("https://", "http://")) else ""


def _draft():
    """The engine's draft_review.py: the one place that knows what a reviewed draft is."""
    spec = importlib.util.spec_from_file_location(
        "jobapply_draft_review", os.path.join(paths.ENGINE_DIR, "draft_review.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def answers(text, draft=None):
    """[{"q", "a", "from", "new"}] of 'Q? -> A | Q2? -> B'; [] when nothing was asked."""
    return [{"q": q, "a": a, "new": "new" in tags,
             "from": "You" if "you" in tags else
                     "Written by the AI" if "writer" in tags else
                     "Your profile and saved answers"}
            for q, a, tags in (draft or _draft()).parse(text)]


def why_it_fits(text):
    text = (text or "").strip()
    if text.lower().startswith("manual pick"):
        return "You picked this job yourself."
    return text


def _open(row, draft):
    """A prepared row plus everything the page shows and the approval covers."""
    root = paths.DATA_ROOT or paths.ENGINE_DIR
    row["link"] = web_link(row["url"])
    row["when"] = words.when_utc(row["status_updated_at"])
    row["why"] = why_it_fits(row["relevance_reason"])
    row["cv"] = draft.cv_name(row)
    row["cv_open"] = row["cv"] in state.cv_pdfs()
    row["answers"] = answers(row["extra_questions"], draft)
    row["letters"] = [name for name, _path in draft.letters(root, row)]
    row["version"] = draft.version(root, row)
    row["asks"] = (row["notes"] or "").startswith(draft.REVIEW_NOTES)
    if not row["version"]:
        row["block"] = ("The CV of this application is not in your profile any more. Choose it "
                        "again in Profile, or send this one yourself.")
    elif any(entry["new"] and not entry["a"] for entry in row["answers"]):
        row["block"] = "Answer the open question first."
    else:
        row["block"] = ""
    return row


_COLUMNS = ("SELECT job_id, url, title, company, location, status_updated_at, relevance_reason, "
            "cv_file, extra_questions, job_description, notes FROM applications ")


def jobs():
    """Every prepared application, newest first, ready for the page."""
    draft = _draft()
    return [_open(row, draft) for row in
            _query(_COLUMNS + "WHERE status='prepared' ORDER BY status_updated_at DESC")]


def get(job_id):
    """The prepared application of one job, or None."""
    rows = _query(_COLUMNS + "WHERE job_id=? AND status='prepared'", (job_id,))
    return _open(rows[0], _draft()) if rows else None


def letter(job_id, name):
    """The path of a letter this prepared application names, or ''."""
    rows = _query(_COLUMNS + "WHERE job_id=? AND status='prepared'", (job_id,))
    found = dict(_draft().letters(paths.DATA_ROOT or paths.ENGINE_DIR, rows[0])) if rows else {}
    return found.get(name, "")


def unconfirmed():
    """Submit was pressed, no confirmation was seen, and no run is working on it now."""
    if live.round_busy():
        return []
    rows = _query("SELECT job_id, url, title, company, status_updated_at FROM applications "
                  "WHERE status='pending' ORDER BY status_updated_at DESC")
    for row in rows:
        row["link"] = web_link(row["url"])
        row["when"] = words.when_utc(row["status_updated_at"])
    return rows


def taken_ids():
    """Every job_id that has an application row, whatever its status."""
    return {row["job_id"] for row in _query("SELECT job_id FROM applications")}


def act(action, job_id, *more):
    """sent | discard | restore | confirm | not-sent | answer, through the engine's script.
    True when it was written."""
    env = dict(os.environ)
    env["JOBAPPLY_DATA"] = paths.DATA_ROOT or paths.ENGINE_DIR
    try:
        done = subprocess.run(
            [sys.executable, PREPARED_ACTIONS_PY, action, "--job-id=" + job_id, "--json"]
            + list(more),
            capture_output=True, timeout=TIMEOUT_S, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0
