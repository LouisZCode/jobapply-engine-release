"""app/lib/ready.py — the prepared applications (ANY-USER-001 C4).

Reads applications.db READ-ONLY. Every change goes through the engine's
claude_applicator/prepared_actions.py (a subprocess with JOBAPPLY_DATA): the app never
writes SQL."""
import os
import sqlite3
import subprocess
import sys
from urllib.parse import quote

from . import paths, words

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


def answers(text):
    """'Q? -> A | Q2? -> B' as [(question, answer)]. Tolerant: a piece without '->'
    belongs to the answer before it (or stands alone); 'none asked' means none."""
    text = (text or "").strip()
    if not text or text.lower() == "none asked":
        return []
    pairs = []
    for piece in text.split("|"):
        question, arrow, answer = piece.partition("->")
        if arrow:
            pairs.append([question.strip(), answer.strip()])
        elif piece.strip():
            if pairs:
                pairs[-1][1] = (pairs[-1][1] + " | " + piece.strip()).strip()
            else:
                pairs.append([piece.strip(), ""])
    return [(q, a.replace("[writer]", "(written by the AI)")) for q, a in pairs]


def why_it_fits(text):
    text = (text or "").strip()
    if text.lower().startswith("manual pick"):
        return "You picked this job yourself."
    return text


def jobs():
    """Every prepared application, newest first, ready for the page."""
    rows = _query("SELECT job_id, url, title, company, location, status_updated_at, "
                  "relevance_reason, cv_file, extra_questions, job_description "
                  "FROM applications WHERE status='prepared' ORDER BY status_updated_at DESC")
    for row in rows:
        row["link"] = web_link(row["url"])
        row["when"] = words.when_utc(row["status_updated_at"])
        row["why"] = why_it_fits(row["relevance_reason"])
        row["cv"] = os.path.basename(row["cv_file"] or "")
        row["answers"] = answers(row["extra_questions"])
    return rows


def get(job_id):
    """The prepared row of one job, or None."""
    rows = _query("SELECT job_id, title, company FROM applications "
                  "WHERE job_id=? AND status='prepared'", (job_id,))
    return rows[0] if rows else None


def taken_ids():
    """Every job_id that has an application row, whatever its status."""
    return {row["job_id"] for row in _query("SELECT job_id FROM applications")}


def act(action, job_id):
    """sent | discard | restore through the engine's script. True when it was written."""
    env = dict(os.environ)
    env["JOBAPPLY_DATA"] = paths.DATA_ROOT or paths.ENGINE_DIR
    try:
        done = subprocess.run(
            [sys.executable, PREPARED_ACTIONS_PY, action, "--job-id=" + job_id, "--json"],
            capture_output=True, timeout=TIMEOUT_S, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0
