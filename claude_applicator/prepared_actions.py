#!/usr/bin/env python3
"""prepared_actions.py — what the USER does with a prepared application (ANY-USER-001 C4).

    python3 prepared_actions.py sent|discard|restore --job-id X [--json]

  sent     prepared  -> applied (the user submitted it by hand): applied_at = now,
           outcome baseline, notes 'sent by the user'
  discard  prepared  -> discarded (the row stays, so the job is never prepared again)
  restore  discarded -> prepared

App-side writer only. The job AI never runs it: with JOBAPPLY_ROLE=apply or
JOBAPPLY_GUARD=1 in the environment it refuses (exit 3). The database is
$JOBAPPLY_DATA/applications.db (required, no fallback). One transaction, strict WHERE on
the old status. Exit codes: 0 written · 4 no row in the expected status · 1 runtime error ·
2 usage (or JOBAPPLY_DATA unset) · 3 refused (worker session). --json prints one JSON line
instead of the plain one. Stdlib only.
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

UTC_FMT = "%Y-%m-%d %H:%M:%S"
SENT_NOTES = "sent by the user"

# action -> (old status, new status, SQL). Every '?' before the job id takes `now`.
ACTIONS = {
    "sent": ("prepared", "applied",
             "UPDATE applications SET status='applied', applied_at=?, status_updated_at=?, "
             "outcome='no_response', outcome_at=?, notes='" + SENT_NOTES + "' "
             "WHERE job_id=? AND status='prepared'"),
    "discard": ("prepared", "discarded",
                "UPDATE applications SET status='discarded', status_updated_at=? "
                "WHERE job_id=? AND status='prepared'"),
    "restore": ("discarded", "prepared",
                "UPDATE applications SET status='prepared', status_updated_at=? "
                "WHERE job_id=? AND status='discarded'"),
}


def finish(args, rc, message, status=None):
    if args.json:
        print(json.dumps({"ok": rc == 0, "action": args.action, "job_id": args.job_id,
                          "status": status, "message": message}))
    else:
        print("prepared_actions: " + message)
    return rc


def main(argv=None):
    parser = argparse.ArgumentParser(prog="prepared_actions.py",
                                     description="Finish a prepared application.")
    parser.add_argument("action", choices=sorted(ACTIONS))
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--json", action="store_true", help="print one JSON line")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if os.environ.get("JOBAPPLY_ROLE") == "apply" or os.environ.get("JOBAPPLY_GUARD") == "1":
        return finish(args, 3, "refused: only the user can do this, never the AI")
    root = os.environ.get("JOBAPPLY_DATA")
    if not root:
        return finish(args, 2, "JOBAPPLY_DATA is not set")
    db_path = os.path.join(root, "applications.db")
    if not os.path.isfile(db_path):
        return finish(args, 1, "no database at {}".format(db_path))

    old, new, sql = ACTIONS[args.action]
    now = datetime.now(timezone.utc).strftime(UTC_FMT)
    values = [now] * (sql.count("?") - 1) + [args.job_id]
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(sql, values).rowcount
            conn.commit()
        finally:
            conn.close()   # an uncommitted transaction is rolled back here
    except (sqlite3.Error, ValueError) as exc:
        return finish(args, 1, "could not write the database ({})".format(exc))
    if changed != 1:
        return finish(args, 4, "no {} job with id {}".format(old, args.job_id))
    return finish(args, 0, "{} is now {}".format(args.job_id, new), new)


if __name__ == "__main__":
    sys.exit(main())
