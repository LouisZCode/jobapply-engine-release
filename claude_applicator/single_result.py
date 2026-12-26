#!/usr/bin/env python3
"""single_result.py — the result file of ONE single-job run (ANY-USER-001 C4).

apply_one.sh calls this from its EXIT trap:

    <data root>/output/single/<ts>.json
    {"ts","kind":"link|approved","url","job_id","rc",
     "outcome":"applied|prepared|skipped|failed","code","reason","cost_usd"}

Evidence, strongest first: the job's database row written by THIS run (read-only), the
APPLY END lines and skipped_* markers of this run's log, the wrapper's own stop reason and
exit code. Without --launched (no worker started) only the last one counts. `code` is from
the C2 list, empty for applied / prepared. It NEVER fails the apply: always exit 0, one
plain line when the file cannot be written. Stdlib only.
"""
import argparse
import json
import os
import re
import sqlite3
import sys

CODES = ("already_applied", "duplicate_posting", "blocklist", "cooldown", "active_pipeline",
         "ghost", "title_excluded", "role_mismatch", "level", "location", "language",
         "no_answer", "needs_review", "letter_review", "account_required", "captcha", "unreadable", "closed",
         "submit_failed", "other")

# run-log marker -> code (CLAUDE.template.md)
MARKERS = {
    "dedup_violation": "already_applied",
    "skipped_duplicate_posting": "duplicate_posting",
    "skipped_blocklist": "blocklist",
    "skipped_reapply_cooldown": "cooldown",
    "skipped_active_pipeline": "active_pipeline",
    "skipped_ghost": "ghost",
    "skipped_language": "language",
    "skipped_no_answer": "no_answer",
    "skipped_writer_review": "letter_review",
    "skipped_account_required": "account_required",
    "skipped_external": "other",
    "skipped_no_cv": "other",
}

WORDS = {
    "already_applied": "you already have this job",
    "duplicate_posting": "you already applied to the same role at this company",
    "blocklist": "the company is on your Don't apply to list",
    "cooldown": "the company rejected you after an interview not long ago",
    "active_pipeline": "you are already in a hiring process with this company",
    "ghost": "the company never answered your earlier applications",
    "language": "the job asks for a language that is not on your list",
    "no_answer": "the form asked a question that has no saved answer",
    "needs_review": "the form asked something you have not checked yet",
    "letter_review": "a cover letter is waiting for your review",
    "account_required": "the site asks you to create an account or sign in",
    "captcha": "the site asked for a human check",
    "closed": "the job is closed",
    "submit_failed": "the form could not be sent",
}

RC_REASONS = {
    1: "the run could not start",
    64: "the chosen AI could not be started",
    65: "the AI could not be reached",
    66: "your saved program could not be refreshed",
    67: "the browser tool does not work",
    68: "the browser could not be used properly, so the run stopped",
    69: "the AI provider did not answer",
    70: "your CV file is not ready",
    71: "the time limit was reached",
    72: "LinkedIn is signed out",
    73: "there is no prepared application for this job",
    74: "you stopped it",
    75: "the application changed after you approved it",
}

_APPLY_END = re.compile(
    r"APPLY END:\s*job_id=([A-Za-z0-9_-]+)\s*\|\s*(applied|prepared|submit_failed|abandoned)"
    r"\b[:\s]*(.*)", re.IGNORECASE)
_APPLY_START = re.compile(r"APPLY START:\s*job_id=([A-Za-z0-9_-]+)")
_MARKER = re.compile(r"\b(dedup_violation|skipped_[a-z_]+)\b[`*]*\s*:?\s*(.*)")
_LINKEDIN_ID = re.compile(r"linkedin\.com/jobs/view/(?:[^/?#]*-)?(\d+)")


def one_line(text, limit=300):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def read_logs(paths):
    """The lines of every run-log copy, in order; a missing file is simply empty."""
    lines = []
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines.extend(fh.read().splitlines())
        except OSError:
            continue
    return lines


def parse_logs(lines):
    """(job_id seen, {verb: note} of APPLY END lines, last skip (code, text), red flag line)."""
    job_id, ends, skip, red = "", {}, None, ""
    for line in lines:
        start = _APPLY_START.search(line)
        if start:
            job_id = start.group(1)
        end = _APPLY_END.search(line)
        if end:
            job_id = end.group(1)
            ends[end.group(2).lower()] = one_line(end.group(3))
            continue
        mark = _MARKER.search(line)
        if mark and mark.group(1) in MARKERS:
            rest = one_line(mark.group(2))
            if rest.lower() in ("0", "none", "-"):
                continue   # a count in a summary block, not a skip
            code = MARKERS[mark.group(1)]
            if mark.group(1) == "skipped_external" and "captcha" in rest.lower():
                code = "captcha"
            skip = (code, rest)
        if line.startswith("RED FLAG") or line.startswith("PREFLIGHT STOP"):
            red = one_line(line)
    return job_id, ends, skip, red


def find_row(db_path, job_id, url, since):
    """The applications row of this job (a dict) or None. Read-only."""
    if not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect("file:{}?mode=ro".format(db_path), uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            cols = "job_id, status, notes, first_seen, status_updated_at"
            if job_id:
                row = conn.execute("SELECT {} FROM applications WHERE job_id=?".format(cols),
                                   (job_id,)).fetchone()
            else:
                row = conn.execute("SELECT {} FROM applications WHERE url=?".format(cols),
                                   (url,)).fetchone()
                if row is None and since:
                    new = conn.execute("SELECT {} FROM applications WHERE first_seen >= ?"
                                       .format(cols), (since,)).fetchall()
                    row = new[0] if len(new) == 1 else None
            return dict(row) if row is not None else None
        finally:
            conn.close()
    except Exception:
        return None


def abandoned_code(note):
    low = note.lower()
    if "new question" in low or "no answer" in low:
        return "no_answer"
    if "captcha" in low or "verification" in low:
        return "captcha"
    if "closed" in low or "no longer" in low:
        return "closed"
    if "account" in low or "sign in" in low:
        return "account_required"
    return "other"


def derive(kind, rc, launched, row, since, ends, skip, red, stop_reason, summary, round_id=""):
    """(outcome, code, reason)."""
    fallback = stop_reason or RC_REASONS.get(rc) or ""
    if not launched:
        return "failed", "other", fallback or "the run stopped before the AI started"

    status = (row or {}).get("status")
    # "written by this run": a link run creates its row; an approved run moves one.
    stamp = "status_updated_at" if kind == "approved" else "first_seen"
    ours = bool(row) and (not since or (row.get(stamp) or "") >= since)

    if ours and status == "applied":
        return "applied", "", "application sent"
    if ours and status == "prepared" and kind == "link":
        return "prepared", "", "prepared, ready for you to send"
    if ours and status == "pending":
        return ("failed", "submit_failed",
                "it is not confirmed that the application was sent — check by hand")
    if "applied" in ends:
        return ("applied", "", "the AI reported it sent, but it is not recorded — check by "
                               "hand before sending again")
    if kind == "approved" and status == "prepared" and round_id and (
            (row.get("notes") or "").endswith("({})".format(round_id))):
        return "skipped", "needs_review", WORDS["needs_review"]
    if status == "pending":   # left by an earlier run: still nobody knows whether it was sent
        return ("failed", "submit_failed",
                "an earlier application to this job is not confirmed — check by hand")
    if rc == 74:
        return "skipped", "other", RC_REASONS[74]
    if "submit_failed" in ends:
        return "failed", "submit_failed", WORDS["submit_failed"]
    if "abandoned" in ends:
        note = ends["abandoned"]
        code = abandoned_code(note)
        if code == "other" and skip:   # the log's own skip marker says more
            return "skipped", skip[0], WORDS.get(skip[0]) or skip[1]
        outcome = "failed" if code == "other" else "skipped"
        return outcome, code, WORDS.get(code) or note or "the AI gave up on this application"
    if skip:
        code, text = skip
        return "skipped", code, WORDS.get(code) or text or "the job was skipped"
    if red:
        code = "captcha" if "captcha" in red.lower() else "other"
        return "failed", code, red
    if rc == 0 and kind == "link" and row and not ours:
        reason = ("you discarded this job earlier" if status == "discarded"
                  else WORDS["already_applied"])
        return "skipped", "already_applied", reason
    return "failed", "other", fallback or summary or "the AI ended without saying what happened"


def trace_facts(trace):
    """(first words of the AI's final answer, cost or None) — best effort."""
    if not trace or not os.path.isfile(trace):
        return "", None
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from obs_common import trace_result
        res = trace_result(trace)
        cost = res.get("cost_usd")
        return one_line(res.get("summary")), (round(cost, 4) if cost is not None else None)
    except Exception:
        return "", None


def build(args):
    job_id, ends, skip, red, row = args.job_id, {}, None, "", None
    summary, cost = trace_facts(args.trace)
    if args.launched:
        seen, ends, skip, red = parse_logs(read_logs(args.run_log))
        if not job_id:
            found = _LINKEDIN_ID.search(args.url)
            job_id = seen or (found.group(1) if found else "")
        row = find_row(os.path.join(args.data_root, "applications.db"),
                       job_id, args.url, args.since)
        if row and not job_id:
            job_id = row["job_id"]
    outcome, code, reason = derive(args.kind, args.rc, args.launched, row, args.since,
                                   ends, skip, red, args.reason, summary, args.ts)
    if code and code not in CODES:
        code = "other"
    return {"ts": args.ts, "kind": args.kind, "url": args.url, "job_id": job_id, "rc": args.rc,
            "outcome": outcome, "code": code, "reason": one_line(reason), "cost_usd": cost}


def write_atomic(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "{}.tmp.{}".format(path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)   # ASCII-escaped: safe under any locale
        fh.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="single_result.py")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--ts", required=True)
    parser.add_argument("--kind", required=True, choices=("link", "approved"))
    parser.add_argument("--rc", required=True, type=int)
    parser.add_argument("--url", default="")
    parser.add_argument("--job-id", default="")
    parser.add_argument("--since", default="", help="run start, UTC 'YYYY-MM-DD HH:MM:SS'")
    parser.add_argument("--launched", action="store_true", help="a worker was started")
    parser.add_argument("--run-log", action="append", default=[])
    parser.add_argument("--trace", default="")
    parser.add_argument("--reason", default="", help="the wrapper's own stop reason")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
        path = os.path.join(args.data_root, "output", "single", "{}.json".format(args.ts))
        write_atomic(path, build(args))
    except (Exception, SystemExit) as exc:
        print("single_result: could not write the result file ({})".format(one_line(exc, 120)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
