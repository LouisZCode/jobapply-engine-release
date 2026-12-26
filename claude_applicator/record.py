#!/usr/bin/env python3
"""record.py — the ONLY way the job AI writes an application into applications.db
(DBTOOL-001 Proposal-1, 2026-12-13).

The worker never writes the `applications` table with SQL — no INSERT/UPDATE/DELETE
through the sqlite MCP tool or the sqlite3 CLI, no own python (TL-059: a heredoc wrote a
row straight past the guard). Every write is ONE command of this script: named arguments
only, one row, one transaction, ONE plain line on success. The DB path is resolved from
JOBAPPLY_DATA (required; no fallback) — never taken from an argument. All
SQL is parameterised. Timestamps are stamped here (UTC 'YYYY-MM-DD HH:MM:SS', the exact
format the daily-cap query string-compares against); `worker`/`model` are stamped from
the JOBAPPLY_WORKER / JOBAPPLY_WORKER_MODEL environment the launching wrapper exports.

The commands, in plain words:
  pending   Live mode, right BEFORE the final Submit click (program step 4.7): writes
            ONE row with status='pending' (notes='pending submit', applied_at /
            outcome / outcome_at NULL). If the submit then fails, this row is left for
            the wrapper's reconcile_pending.py to settle — the worker never deletes.
  applied   Live mode, right AFTER the submit was confirmed (program step 4.8): the ONE
            finalise UPDATE — status='applied', applied_at=now (when the submit was
            CONFIRMED), outcome='no_response' (the F-4 baseline) — matched strictly
            against job_id AND status='pending'. When no pending row matches (never
            written, already finalised, or already removed) it exits 4 and writes
            nothing.
  prepared  Prepare mode, at the review screen (program step 4.8): writes ONE row with
            status='prepared' (notes='prepared, submit-ready (awaiting human submit)'),
            the F-4 baseline already set, applied_at NULL — a human sends it.

Before ANY write this script runs db_rules.check_new_row (the rails CM's suppression
rules: duplicate, reapply cooldown, active pipeline, blocklist, ghost, duplicate
posting — the same rules program steps 2/4.2 teach). On a deny it prints the deny
message(s) and exits 3 WITHOUT writing (the worker logs `dedup_violation: <job_id>` and
moves on). db_rules is imported guarded: while the module is absent the checks simply
don't run yet (the guard hook still binds the session). A duplicate INSERT that slips
past then is refused the same way — exit 3; the existing row (the record of the FIRST
application) is never overwritten, and nothing is ever upserted or deleted.

APPROVED JOB (ANY-USER-001 C4): when the wrapper (apply_one.sh --approved) exported
JOBAPPLY_APPROVED_JOB=<job_id>, `pending` for EXACTLY that job may move its `prepared` row
to `pending` (notes 'pending submit (approved)'). url, title, company, location,
first_seen and the job description stay as the user reviewed them; extra_questions is
what was really answered. Only the duplicate rule for that one row is waived — every other
rule and limit binds. The approval covers ONE version of the draft (draft_review.py): a
changed CV, letter or answer, or a question the user has not seen, writes no pending row.
It prints `REVIEW NEEDED: …`, exits 3, and new answers go into the draft for the user.
  review    approved job only: the form asks something the draft does not have. Saves the
            question (and the profile's answer, or nothing) in the draft; nothing is sent.

STOP (STOP-001): once the user pressed Stop for this run, `pending` prints `STOP REQUESTED: …`
and exits 3, so no further Submit starts.

LIMITS (CAP-001): `pending` and `prepared` — never `applied` — also refuse once the
count of today (since local midnight) reached DAILY_APPLY_CAP (run_config.txt) or, when the wrapper
exported JOBAPPLY_ROUND_LIMIT + JOBAPPLY_ROUND_START, once this round's own rows reached
the round limit. A limit prints one `LIMIT REACHED: …` line, exits 3 and writes nothing;
see db_rules.limit_denial (fails closed: an unreadable count refuses too).

The long text (the full JD) travels only via --jd-file (a temp-file path); everything
else is a short named argument. Exit codes: 0 written · 3 denied/duplicate · 4 applied
with no pending row · 1 loud runtime error (missing DB, unreadable --jd-file) · 2
argparse usage. Stdlib only, plain python3 — same contract as the other engine helpers.
"""
import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

try:
    import draft_review
except ImportError:   # an approved job is then refused (send_approved); the rest works as before
    draft_review = None

UTC_FMT = "%Y-%m-%d %H:%M:%S"

PENDING_NOTES = "pending submit"
APPROVED_NOTES = "pending submit (approved)"   # reconcile_pending.py reads this marker
PREPARED_NOTES = "prepared, submit-ready (awaiting human submit)"
CLEAN_NOTES = "clean submission"
REVIEW_LINE = ("REVIEW NEEDED: {}. Do NOT click Submit. Unless this line tells you to run the command "
               "again: close the form without sending, write 'APPLY END: job_id=<job_id> | "
               "abandoned: new question' and wrap up.")

# The columns record.py writes, in INSERT order — the row dict is keyed by these.
COLUMNS = ("job_id", "url", "title", "company", "location", "posted_at", "first_seen",
           "relevance", "relevance_reason", "status", "applied_at", "status_updated_at",
           "notes", "job_description", "extra_questions", "apply_email", "cv_file",
           "outcome", "outcome_at", "worker", "model", "ats_host")

# The ONE finalise UPDATE (rails allows exactly this shape, nothing else): six columns,
# WHERE pinned to job_id AND status='pending'. Never extended here without rails.
FINALISE_SQL = ("UPDATE applications SET status='applied', applied_at=?, "
                "status_updated_at=?, outcome='no_response', outcome_at=?, notes=? "
                "WHERE job_id=? AND status='pending'")

try:
    import db_rules  # type: ignore # rails' suppression rules (guarded until it lands)
except ImportError:
    db_rules = None


def data_root():
    # No fallback to the engine dir: there, applications.db can be a symlink into a real
    # user's data (bind_user.sh) — a run without JOBAPPLY_DATA must write nothing (DBTOOL-001).
    root = os.environ.get("JOBAPPLY_DATA")
    if not root:
        print("record.py: JOBAPPLY_DATA is not set — refusing to guess which database to write.",
              file=sys.stderr)
        sys.exit(2)
    return root


def resolve_db():
    return os.path.join(data_root(), "applications.db")


def now_utc():
    # tz-aware now() instead of utcnow() — same UTC wall clock, but no DeprecationWarning
    # on python 3.12+ (the worker must see ONE plain line, never warning noise).
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def load_jd(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def run_rules(db_path, row, waive_duplicate_of=None):
    """rails' check_new_row: deny messages, empty list = ok. Absent module = no checks."""
    if db_rules is None:
        return []
    extra = {"waive_duplicate_of": waive_duplicate_of} if waive_duplicate_of else {}
    return db_rules.check_new_row(db_path, row, data_root=data_root(), env=dict(os.environ),
                                  **extra)


def approved_row(db_path, job_id):
    """The `prepared` row the user approved for submit, or None — None also for every job
    but the one in JOBAPPLY_APPROVED_JOB, so nothing is loosened for another job_id."""
    approved = os.environ.get("JOBAPPLY_APPROVED_JOB") or ""
    if approved != job_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", approved):
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute("SELECT * FROM applications WHERE job_id=? AND status='prepared'",
                             (job_id,)).fetchone()
        return dict(found) if found is not None else None
    finally:
        conn.close()


def stop_requested():
    """True when the user asked to stop THIS run (worker_lib.sh, STOP-001)."""
    run = os.environ.get("JOBAPPLY_ROUND_ID") or ""
    try:
        with open(os.path.join(data_root(), "output", ".apply.lock", "stop"), encoding="utf-8") as fh:
            return bool(run) and fh.readline().strip() == run
    except (OSError, UnicodeError):
        return False


def back_to_review(db_path, job_id, answers, why):
    """The draft goes back to the user with what the form asks now. Nothing is sent."""
    conn = sqlite3.connect(db_path)
    try:
        changed = conn.execute(
            "UPDATE applications SET extra_questions=?, notes=? "
            "WHERE job_id=? AND status='prepared'",
            (answers, "{} ({})".format(draft_review.REVIEW_NOTES,
                                       os.environ.get("JOBAPPLY_ROUND_ID") or ""), job_id)).rowcount
        conn.commit()
    except sqlite3.Error as exc:
        print("record: ERROR writing {} ({})".format(db_path, exc))
        return 1
    finally:
        conn.close()
    if changed != 1:
        print("record: {} is no longer prepared — nothing written".format(job_id))
        return 3
    print(REVIEW_LINE.format(why))
    return 3


def approval_refusal(saved, args):
    """Why the approval does not cover what is about to be sent, or ''."""
    if draft_review is None:
        return "the approved version cannot be checked"
    approved = os.environ.get("JOBAPPLY_APPROVED_VERSION") or ""
    if not approved or draft_review.version(data_root(), saved, uploaded=True) != approved:
        return "the application changed after it was approved"
    if os.path.basename(args.cv_file or "") != draft_review.cv_name(saved):
        return "another CV was used than the approved one"
    if args.extra_questions is None:
        return ("--extra-questions is missing: pass every question the form asked, with its "
                "answer ('none asked' when it asked none), then run this command again")
    return ""


def review(args):
    """`record.py review`: the approved form asks something the user has not seen."""
    db_path = resolve_db()
    saved = approved_row(db_path, args.job_id) if os.path.exists(db_path) else None
    if saved is None or draft_review is None:
        print("record: review is only for the approved prepared job — nothing written")
        return 3
    merged, unseen = draft_review.compare(saved["extra_questions"], args.extra_questions)
    if not unseen:
        print("record: nothing new — every question has its approved answer. Use those answers.")
        return 4
    code = back_to_review(db_path, args.job_id, merged, "new or changed: " + "; ".join(unseen))
    return 0 if code == 3 else code


def send_approved(db_path, saved, args):
    """prepared -> pending for the approved job: rules, limits, ONE UPDATE."""
    row = dict(saved)
    row["company"] = saved["company"] or args.company
    row["title"] = saved["title"] or args.title
    denies = run_rules(db_path, row, waive_duplicate_of=args.job_id)
    if denies:
        for message in denies:
            print(message)
        return 3
    refusal = approval_refusal(saved, args)
    if refusal:
        print(REVIEW_LINE.format(refusal))
        return 3
    merged, unseen = draft_review.compare(saved["extra_questions"], args.extra_questions, sending=True)
    if unseen:
        return back_to_review(db_path, args.job_id, merged, "new or changed: " + "; ".join(unseen))
    answers = draft_review.reviewed(saved["extra_questions"])
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        limit = limit_check(conn, "pending")   # the row is still `prepared`: not counted
        if limit:
            conn.rollback()
            print(limit)
            return 3
        changed = conn.execute(
            "UPDATE applications SET status='pending', status_updated_at=?, notes=?, "
            "applied_at=NULL, outcome=NULL, outcome_at=NULL, extra_questions=?, cv_file=?, "
            "apply_email=?, ats_host=?, worker=?, model=? "
            "WHERE job_id=? AND status='prepared'",
            (now_utc(), APPROVED_NOTES, answers, args.cv_file, args.apply_email,
             args.ats_host or saved["ats_host"], os.environ.get("JOBAPPLY_WORKER"),
             os.environ.get("JOBAPPLY_WORKER_MODEL"), args.job_id)).rowcount
        if changed != 1:
            conn.rollback()
            print("dedup violation: {} is no longer prepared — nothing written".format(args.job_id))
            return 3
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        print("record: ERROR writing {} ({})".format(db_path, exc))
        return 1
    finally:
        conn.close()
    print("recorded pending: {} {} — {}".format(args.job_id, row["company"], row["title"]))
    return 0


def limit_check(conn, status):
    """rails' limit_denial (CAP-001): the plain refusal line, or None. Absent module =
    no checks (the same guarded import as the rules)."""
    if db_rules is None:
        return None
    return db_rules.limit_denial(conn, status, data_root=data_root(), env=dict(os.environ))


def insert_row(args, status):
    """One `pending` or `prepared` row: rules first, then ONE INSERT in ONE transaction."""
    db_path = resolve_db()
    if not os.path.exists(db_path):
        print("record: no database at {} — nothing to write".format(db_path))
        return 1
    try:
        jd = load_jd(args.jd_file)
    except OSError as exc:
        print("record: could not read --jd-file {} ({})".format(args.jd_file, exc))
        return 1
    if status == "pending" and stop_requested():
        print("STOP REQUESTED: the user stopped this run. Do NOT click Submit. Close the form "
              "without sending, write 'APPLY END: job_id={} | abandoned: stopped by the user' "
              "and start nothing more.".format(args.job_id))
        return 3
    if status == "pending":
        try:
            saved = approved_row(db_path, args.job_id)
        except sqlite3.Error as exc:
            print("record: ERROR reading {} ({})".format(db_path, exc))
            return 1
        if saved is not None:
            return send_approved(db_path, saved, args)
    now = now_utc()
    row = {
        "job_id": args.job_id, "url": args.url, "title": args.title,
        "company": args.company, "location": args.location, "posted_at": args.posted_at,
        "first_seen": now, "relevance": "pass", "relevance_reason": args.relevance_reason,
        "status": status, "applied_at": None, "status_updated_at": now,
        "notes": PENDING_NOTES if status == "pending" else PREPARED_NOTES,
        "job_description": jd, "extra_questions": ("none asked" if args.extra_questions is None
                            else args.extra_questions),
        "apply_email": args.apply_email, "cv_file": args.cv_file,
        "outcome": None if status == "pending" else "no_response",
        "outcome_at": None if status == "pending" else now,
        "worker": os.environ.get("JOBAPPLY_WORKER"),
        "model": os.environ.get("JOBAPPLY_WORKER_MODEL"),
        "ats_host": args.ats_host,
    }
    denies = run_rules(db_path, row)
    if denies:
        for message in denies:
            print(message)
        return 3
    insert_sql = "INSERT INTO applications ({}) VALUES ({})".format(
        ", ".join(COLUMNS), ", ".join(["?"] * len(COLUMNS)))
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        # CAP-001: the limits, counted on THIS connection inside the write transaction
        # (after the suppression rules: a duplicate is still "skip this job", a limit
        # is "stop"). Only here — `applied` never asks: finalising a row that is
        # already pending must not be refused.
        limit = limit_check(conn, status)
        if limit:
            conn.rollback()
            print(limit)
            return 3
        conn.execute(insert_sql, [row[column] for column in COLUMNS])
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        print("dedup violation: {} is already recorded — the existing row stands, "
              "nothing written".format(args.job_id))
        return 3
    except sqlite3.Error as exc:
        conn.rollback()
        print("record: ERROR writing {} ({})".format(db_path, exc))
        return 1
    finally:
        conn.close()
    print("recorded {}: {} {} — {}".format(status, args.job_id, args.company, args.title))
    return 0


def mark_applied(args):
    """The ONE finalise UPDATE on the pending row; exit 4 when none matched."""
    db_path = resolve_db()
    if not os.path.exists(db_path):
        print("record: no database at {} — nothing to write".format(db_path))
        return 1
    now = now_utc()
    notes = args.notes or CLEAN_NOTES
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        pending = conn.execute(
            "SELECT company, title FROM applications WHERE job_id=? AND status='pending'",
            (args.job_id,),
        ).fetchone()
        if pending is None:
            conn.rollback()
            print("no pending row for {} — nothing to finalise".format(args.job_id))
            return 4
        conn.execute(FINALISE_SQL, (now, now, now, notes, args.job_id))
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        print("record: ERROR writing {} ({})".format(db_path, exc))
        return 1
    finally:
        conn.close()
    print("recorded applied: {} {} — {}".format(args.job_id, pending[0], pending[1]))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="record.py",
        description="The only writer of applications.db (pending / applied / prepared).")
    commands = parser.add_subparsers(dest="cmd", required=True)

    def add_row_arguments(sp):
        sp.add_argument("--job-id", required=True, help="job id parsed from the job URL")
        sp.add_argument("--url", required=True, help="the posting/application link")
        sp.add_argument("--title", required=True, help="job title as posted")
        sp.add_argument("--company", required=True, help="company as posted")
        sp.add_argument("--location", help="location as posted")
        sp.add_argument("--posted-at", help="posted text as shown ('2 hours ago' etc.)")
        sp.add_argument("--relevance-reason", required=True,
                        help="ONE line on why the gate passed (description signals)")
        sp.add_argument("--cv-file", required=True, help="CV file name ACTUALLY sent")
        sp.add_argument("--apply-email", required=True, help="email used on THIS application")
        sp.add_argument("--ats-host", help="registrable ATS domain; omit for Easy Apply")
        sp.add_argument("--extra-questions", default=None,
                        help="'Q? -> A | ...'; default 'none asked'")
        sp.add_argument("--jd-file", required=True,
                        help="temp file holding the FULL JD text (long text never on the CLI)")

    pending = commands.add_parser("pending", help="live mode: the pending row BEFORE Submit")
    add_row_arguments(pending)
    prepared = commands.add_parser("prepared", help="prepare mode: the submit-ready row")
    add_row_arguments(prepared)
    applied = commands.add_parser("applied", help="live mode: finalise the pending row")
    applied.add_argument("--job-id", required=True, help="job id of the pending row")
    again = commands.add_parser("review", help="approved job: the form asks something new")
    again.add_argument("--job-id", required=True, help="the approved job id")
    again.add_argument("--extra-questions", required=True,
                       help="'Q? -> A | ...': every question so far; an unknown answer stays empty")
    applied.add_argument("--notes", default="",
                         help="final notes; default 'clean submission'")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    if args.cmd == "applied":
        return mark_applied(args)
    if args.cmd == "review":
        return review(args)
    return insert_row(args, "prepared" if args.cmd == "prepared" else "pending")


if __name__ == "__main__":
    sys.exit(main())
