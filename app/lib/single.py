"""app/lib/single.py — one job at a time, started by the user (ANY-USER-001 C4 + C7):
"Apply to one job", "Apply anyway" and "Submit for me". The checks before a start, and
the plain words for the result file apply_one.sh leaves in <data root>/output/single/.

The wrapper is the judge (caps, blocklist, every rule); the checks here only refuse
early and say why."""
import importlib.util
import json
import os
import re
import sqlite3
import time
from urllib.parse import quote

from . import jobs, live, paths, ready, state, words

NAMES = ("single_apply", "approved_submit")
JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
# The wrapper's own rule, plus no control characters.
URL_RE = re.compile(r"https://[^/\s\"'\x00-\x1f\x7f][^\s\"'\x00-\x1f\x7f]*", re.IGNORECASE)
MAX_URL = 2000
BANNER_S = 24 * 3600


def valid_job_id(value):
    return isinstance(value, str) and bool(JOB_ID_RE.fullmatch(value))


def valid_url(value):
    return isinstance(value, str) and len(value) <= MAX_URL and bool(URL_RE.fullmatch(value))


def job_link(row):
    """The https address of an "almost matched" entry; LinkedIn's own for a bare id."""
    if valid_url(row.get("url")):
        return row["url"]
    if re.fullmatch(r"[0-9]{6,20}", row.get("job_id") or ""):
        return "https://www.linkedin.com/jobs/view/{}/".format(row["job_id"])
    return ""


def _knob(name):
    try:
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            found = re.findall(r"^" + name + r":[ \t]*([^#\s]*)", fh.read(), re.M)
    except (OSError, UnicodeError):
        return ""
    return found[0] if len(found) == 1 else ""


def run_mode():
    """"prepare" | "live" | "" — from the file the wrapper itself reads."""
    mode = _knob("MODE")
    return mode if mode in ("prepare", "live") else ""


def busy_reason():
    if jobs.is_running():
        return "Wait for the current job to finish."
    if live.round_busy():
        return "A run is working right now. Wait for it to finish."
    return ""


def cap_reached(mode):
    """True only when the engine's own limit rule can be read and says no."""
    if not _knob("DAILY_APPLY_CAP").isdigit() or not os.path.isfile(paths.APPLICATIONS_DB):
        return False
    try:
        spec = importlib.util.spec_from_file_location(
            "jobapply_db_rules", os.path.join(paths.ENGINE_DIR, "db_rules.py"))
        rules = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rules)
        con = sqlite3.connect("file:{}?mode=ro".format(
            quote(os.path.abspath(paths.APPLICATIONS_DB))), uri=True, timeout=5)
        try:
            return bool(rules.limit_denial(
                con, "pending" if mode == "live" else "prepared",
                data_root=paths.DATA_ROOT or paths.ENGINE_DIR, env={}))
        finally:
            con.close()
    except Exception:
        return False   # the wrapper refuses then, and the result says so


def _refusal(mode, confirmed):
    busy = busy_reason()
    if busy:
        return busy
    if not state.readiness()[1]:
        return "Finish setup first."
    if not mode:
        return "Save your run settings in Schedule first."
    if mode == "live" and confirmed != "yes":
        return "Please confirm that a real application will be sent."
    if cap_reached(mode):
        return "You reached your daily limit of applications. Try again tomorrow."
    return ""


def start_link(url, confirmed, origin, title="", company=""):
    """(ok, message) — apply to the job behind this link, in the saved mode."""
    url = (url or "").strip()
    if not valid_url(url):
        return False, "That is not a job link. Paste the full address. It starts with https://."
    refusal = _refusal(run_mode(), confirmed)
    if refusal:
        return False, refusal
    return jobs.start_single_apply_job(url, origin=origin, title=title, company=company,
                                       mode=run_mode())


def start_approved(job_id, confirmed, version=""):
    """(ok, message) — send one prepared application. Always a real send, and only the
    version the user had on the screen (DRAFT-001)."""
    row = ready.get(job_id) if valid_job_id(job_id) else None
    if row is None:
        return False, "That job is not waiting for you any more."
    if row["block"]:
        return False, row["block"]
    refusal = _refusal("live", confirmed)
    if refusal:
        return False, refusal
    if not version or version != row["version"]:
        return False, "This application changed since you opened the page. Check it again, then send it."
    return jobs.start_approved_submit_job(job_id, version, origin="ready", title=row["title"] or "",
                                          company=row["company"] or "")


def result_dir():
    return os.path.join(paths.DATA_ROOT or paths.ENGINE_DIR, "output", "single")


def read_result(job):
    """The newest result file written by THIS run, or None."""
    kind = "approved" if job.get("name") == "approved_submit" else "link"
    key, want = ("job_id", job.get("job_id")) if kind == "approved" else ("url", job.get("url"))
    try:
        names = sorted(os.listdir(result_dir()), reverse=True)
    except OSError:
        return None
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(result_dir(), name)
        try:
            if os.path.getmtime(path) + 2 < job.get("started_at", 0):
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("kind") == kind and data.get(key) == want:
            return data
    return None


def _why(result):
    """The words after "Not sent because"."""
    rc = result.get("rc") if isinstance(result.get("rc"), int) else None
    code = result.get("code") if isinstance(result.get("code"), str) else ""
    raw = str(result.get("reason") or "")
    if rc in words.EXIT:
        return words.EXIT[rc]
    if "another run is working" in raw:
        return "another run was working. Try again when it has ended"
    if raw.startswith("PREFLIGHT STOP") or "LIMIT REACHED" in raw:
        return "your daily limit of applications was reached"
    if raw.startswith("RED FLAG"):
        return "the site showed a warning"
    if code and code != "other":
        return words.reason(code)
    return "something went wrong on the way"


def describe(result, job):
    """{"tone": ok|warn|bad, "text"} — what happened, in plain words."""
    company = job.get("company") or ""
    to = " to " + company if company else ""
    raw = str((result or {}).get("reason") or "")
    outcome = (result or {}).get("outcome")
    # A stopped run cannot prove that nothing went out.
    if (job.get("status") == "stopped" and (result or {}).get("rc") != 74 and outcome not in ("applied", "prepared")
            and "check by hand" not in raw):
        return {"tone": "warn", "text": "You stopped it. If it was already sending, "
                                        "check the job yourself before you try again."}
    if (result or {}).get("rc") == 74 and outcome not in ("applied", "prepared") \
            and "check by hand" not in raw:
        return {"tone": "warn", "text": "You stopped it. Nothing was sent."}
    if (result or {}).get("code") == "needs_review":
        return {"tone": "warn", "text": "Nothing was sent. The form asked something you have not "
                                        "checked yet. Check the marked answers under Ready for "
                                        "you, then send it again."}
    if result is None:
        return {"tone": "bad", "text": "We do not know what happened. Check the job "
                                       "yourself before you try again."}
    if "check by hand" in raw:
        return {"tone": "warn", "text": "Please check this one yourself: it is not confirmed "
                                        "that your application{} was sent.".format(to)}
    if outcome == "applied":
        return {"tone": "ok", "text": "Sent. Your application{} went out.".format(to)}
    if outcome == "prepared":
        return {"tone": "ok", "text": "Prepared, nothing was sent. You find it under Ready "
                                      "for you."}
    text = words.sentence("Not sent because " + _why(result))
    if job.get("job_id") and ready.get(job["job_id"]):
        text += " It is still under Ready for you."
    return {"tone": "bad" if outcome == "failed" else "warn", "text": text}


def attach_result(job):
    """Called once by jobs.status() after a single-job run ended: the verdict is the
    result file's, not the exit code's."""
    result = read_result(job)
    shown = describe(result, job)
    job = dict(job, result_checked=True, result=shown, ok=shown["tone"] == "ok")
    if not job["ok"]:
        job["harvest_error"] = shown["text"]
    return job


def banner(origin):
    """The last single-job result for the page it was started from, or None."""
    jobs.status()   # resolves a finished run
    job = jobs.current_job() or {}
    if (job.get("name") not in NAMES or job.get("origin") != origin or not job.get("result")
            or time.time() - (job.get("ended_at") or 0) > BANNER_S):
        return None
    label = " at ".join(part for part in (job.get("title"), job.get("company")) if part)
    return dict(job["result"], label=label)
