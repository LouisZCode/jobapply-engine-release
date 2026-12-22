#!/usr/bin/env python3
"""Reconciles leftover status='pending' rows after an apply round (PORT-001 B1, 2026-12-13;
re-implemented from the original engine's f9a5a9d — never a merge source).

Live mode writes a status='pending' row right before the final Submit click
(CLAUDE.template.md step 4.7) and finalises it to status='applied' right after
confirmation (step 4.8) with the ONE UPDATE shape the rails guard allows. A pending row
survives past the round only when the worker crashed or hit the turn cap between those two
steps. This script runs from the WRAPPER (run_scheduled.sh STEP 3c / apply_one.sh), never
from the worker — no guard hook applies here, so it is the ONE sanctioned python writer of
applications.db besides record.py; the workers themselves write applications only through
record.py (DBTOOL-001; the guard denies every other worker write — it does not bind here).

For every status='pending' row, in order:
  (a) a given --run-log has 'APPLY END: job_id=<id> | applied'      -> FINALIZE
  (b) the row has at least one application_events row (a reply)      -> FINALIZE
  (c) a given --run-log has 'APPLY END: job_id=<id> | submit_failed' -> REMOVE (delete the row;
      or '| abandoned'                                                  DB stays successes-only)
  (d) status_updated_at is older than --stale-hours (default 6)      -> STALE (kept, reported)
  (e) none of the above                                              -> YOUNG (kept, silent)
The order is the priority: a row that matches both an '| applied' marker (or an event row) and
a '| submit_failed' marker is FINALIZED, never removed. Any signal that the submit may have
gone through wins over a signal that it failed.

A row the user approved for submit (notes 'pending submit (approved)', ANY-USER-001 C4) is
never removed: where (c) would delete it, it goes back to status='prepared' with the
prepared note (line 'RESTORED <job_id> <reason>'; not counted in the summary).

FINALIZE sets status='applied', applied_at=<the row's own status_updated_at, i.e. roughly when
Submit was clicked>, status_updated_at=now, outcome='no_response', outcome_at=now, and appends
' | finalised by reconcile_pending' to notes -- the same baseline step 4.8 would have written
had the worker not been cut off. REMOVE deletes the row outright (a submit that is known to
have failed leaves no trace, same as it always has for a non-pending failed application).

Prints one line per pending row: '<FINALIZED|REMOVED|STALE|YOUNG> <job_id> <reason>', then a
summary 'reconcile_pending: F finalized, R removed, S stale' as the LAST line always (plain
lines only -- the wrapper echoes them under its [3c] label). Without --apply this is a dry
run: the plan is printed, nothing is written. All writes (when --apply is given) happen inside
one BEGIN IMMEDIATE transaction with a 10s busy_timeout, committed together or rolled back
together on error; after a rollback the summary reports 0 finalized and 0 removed because
nothing was committed -- counters count COMMITTED writes only. Exits 0 for every runtime
error (DB missing, locked, corrupt) -- errors go to stderr but never abort the wrapper's
round, and the summary line is still printed. Only an argparse usage error (a malformed flag)
exits 2 before main() runs; the wrappers pass fixed flags and treat a non-zero rc (or a
missing summary line) as a loud reconcile failure.

Runs AFTER the wrapper's DB backup (run_scheduled.sh STEP 0b) and before db_report.sh, so the
snapshot always predates the settle and the mirror shows settled rows. Stdlib only, plain
python3 (engine scripts stay stdlib + python3; no PyYAML, no app venv needed).
"""
import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime

DEFAULT_DB = os.path.join(os.environ.get("JOBAPPLY_DATA") or os.path.dirname(os.path.abspath(__file__)),
                          "applications.db")
UTC_FMT = "%Y-%m-%d %H:%M:%S"
# The two notes record.py writes (APPROVED_NOTES / PREPARED_NOTES).
APPROVED_NOTES = "pending submit (approved)"
PREPARED_NOTES = "prepared, submit-ready (awaiting human submit)"

# Same marker shape as CLAUDE.template.md steps 4.7/4.8: 'applied' proves the submit
# landed; 'submit_failed' / 'abandoned' proves it did not.
APPLY_END_RE = re.compile(
    r"APPLY END:\s*job_id=(\S+)\s*\|\s*(applied|submit_failed|abandoned)\b",
    re.IGNORECASE,
)


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Finalise or remove leftover status='pending' rows after an apply round "
                     "(dry run unless --apply)."
    )
    p.add_argument("--db", default=DEFAULT_DB, help="path to applications.db (default: $JOBAPPLY_DATA/applications.db, else a sibling of this script)")
    p.add_argument("--run-log", action="append", default=[],
                    help="a run log to scan for APPLY END markers (repeatable)")
    p.add_argument("--stale-hours", type=int, default=6,
                    help="a pending row older than this many hours (status_updated_at) with no "
                         "other signal is reported STALE (default 6)")
    p.add_argument("--apply", action="store_true",
                    help="actually write the changes; default is a dry run that only prints the plan")
    return p.parse_args(argv)


def now_utc_str():
    return datetime.utcnow().strftime(UTC_FMT)


def load_run_log_signals(run_log_paths):
    """Returns (applied_ids, failed_ids): sets of job_ids seen with an 'applied' /
    'submit_failed'-or-'abandoned' APPLY END line across ALL given run logs."""
    applied_ids = set()
    failed_ids = set()
    for path in run_log_paths:
        if not path:
            continue
        try:
            with open(path, "r", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        for m in APPLY_END_RE.finditer(text):
            job_id, verb = m.group(1), m.group(2).lower()
            if verb == "applied":
                applied_ids.add(job_id)
            else:
                failed_ids.add(job_id)
    return applied_ids, failed_ids


def hours_since(ts_str, now_dt):
    try:
        ts = datetime.strptime(ts_str, UTC_FMT)
    except (TypeError, ValueError):
        return None
    return (now_dt - ts).total_seconds() / 3600.0


def plan_for_row(row, applied_ids, failed_ids, event_job_ids, stale_hours, now_dt):
    """Returns (action, reason) for one pending row, in the priority order (a)-(e) above."""
    job_id = row["job_id"]
    if job_id in applied_ids:
        return "FINALIZE", "run log has 'APPLY END: job_id={} | applied'".format(job_id)
    if job_id in event_job_ids:
        return "FINALIZE", "application_events row exists (a reply proves the submission)"
    if job_id in failed_ids:
        return "REMOVE", "run log has 'APPLY END: job_id={} | submit_failed/abandoned'".format(job_id)
    age_hours = hours_since(row["status_updated_at"], now_dt)
    if age_hours is None or age_hours >= stale_hours:
        return "STALE", "status_updated_at older than {}h (or unparsable)".format(stale_hours)
    return "YOUNG", "status_updated_at within the last {}h".format(stale_hours)


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    finalized = removed = stale = 0
    now_dt = datetime.utcnow()
    now_str = now_dt.strftime(UTC_FMT)
    summary = "reconcile_pending: {} finalized, {} removed, {} stale".format(finalized, removed, stale)

    if not os.path.exists(args.db):
        # Never CREATE an empty database as a side effect of looking for pending rows.
        print("reconcile_pending: no database at {} — nothing to reconcile".format(args.db))
        print(summary)
        return 0

    try:
        conn = sqlite3.connect(args.db)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
    except sqlite3.Error as exc:
        print("reconcile_pending: ERROR could not open {} ({})".format(args.db, exc), file=sys.stderr)
        print(summary)
        return 0

    try:
        applied_ids, failed_ids = load_run_log_signals(args.run_log)
        rows = conn.execute(
            "SELECT job_id, status_updated_at, notes FROM applications WHERE status='pending'"
        ).fetchall()
        try:
            event_job_ids = {
                r["job_id"] for r in conn.execute("SELECT DISTINCT job_id FROM application_events").fetchall()
            }
        except sqlite3.Error:
            # An old DB without the F-4 events table: reply-based finalise (b) is simply
            # unavailable — the run-log markers (a)/(c) still settle every row. Never let
            # a missing optional table abort the whole reconcile.
            print("reconcile_pending: note: no application_events table — reply-based finalise unavailable",
                  file=sys.stderr)
            event_job_ids = set()

        if args.apply:
            conn.execute("BEGIN IMMEDIATE")
        try:
            for row in rows:
                action, reason = plan_for_row(
                    row, applied_ids, failed_ids, event_job_ids, args.stale_hours, now_dt
                )
                if action == "REMOVE" and row["notes"] == APPROVED_NOTES:
                    action = "RESTORED"
                print("{} {} {}".format(action, row["job_id"], reason))
                if action == "FINALIZE":
                    if args.apply:
                        new_notes = (row["notes"] or "") + " | finalised by reconcile_pending"
                        conn.execute(
                            "UPDATE applications SET status='applied', applied_at=?, "
                            "status_updated_at=?, outcome='no_response', outcome_at=?, notes=? "
                            "WHERE job_id=? AND status='pending'",
                            (row["status_updated_at"], now_str, now_str, new_notes, row["job_id"]),
                        )
                    finalized += 1  # counted only once the whole transaction commits
                elif action == "REMOVE":
                    if args.apply:
                        conn.execute(
                            "DELETE FROM applications WHERE job_id=? AND status='pending'",
                            (row["job_id"],),
                        )
                    removed += 1
                elif action == "RESTORED":
                    if args.apply:
                        conn.execute(
                            "UPDATE applications SET status='prepared', status_updated_at=?, "
                            "notes=?, applied_at=NULL, outcome='no_response', outcome_at=? "
                            "WHERE job_id=? AND status='pending'",
                            (now_str, PREPARED_NOTES, now_str, row["job_id"]),
                        )
                elif action == "STALE":
                    stale += 1
            if args.apply:
                conn.commit()
        except sqlite3.Error as exc:
            if args.apply:
                conn.rollback()
                # nothing was committed, so the summary must not claim any write
                finalized = removed = 0
            print("reconcile_pending: ERROR during reconcile ({})".format(exc), file=sys.stderr)
    except sqlite3.Error as exc:
        print("reconcile_pending: ERROR while querying {} ({})".format(args.db, exc), file=sys.stderr)
    finally:
        conn.close()

    print("reconcile_pending: {} finalized, {} removed, {} stale".format(finalized, removed, stale))
    return 0


if __name__ == "__main__":
    sys.exit(main())
