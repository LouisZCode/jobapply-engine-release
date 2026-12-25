#!/usr/bin/env python3
"""record_check.py — self-test for record.py with built-in cleanup (DBTOOL-001
follow-up, 2026-12-13; owner: "create a test to verify these tools work ... include
a way to delete the elements we just added, just to check they work before we give
them to an AI").

In one breath: this script exercises every behaviour record.py — and the db_rules
suppression layer behind it — promises, by running record.py as a SUBPROCESS with
JOBAPPLY_DATA set, exactly the way the AI calls it. It then DELETES exactly what it
added: every row it writes carries a unique job_id prefix `selftest-<timestamp>-`,
cleanup removes precisely those rows, verifies the table is back to its starting
count, removes the language stamps it wrote, and (default mode) removes the whole
temp data root. One plain `PASS|FAIL <step> — <what>` line per step, the summary
`record_check: X passed, Y failed` as the LAST line, exit 0 only when everything
passed.

The steps, in order (each keeps its own job id under the run prefix):

  1 pending-row         `record.py pending` writes one row: status pending,
                        notes 'pending submit', applied_at/outcome/outcome_at NULL,
                        every column as given, UTC stamps, worker/model from the env.
  2 duplicate-denied    the same job pending again: exit 3, nothing added.
  3 applied-finalise    `record.py applied`: the row becomes status applied with
                        applied_at set and the F-4 baseline (outcome no_response).
  4 applied-no-pending  `record.py applied` for a job with no pending row:
                        exit 4, nothing written.
  5 prepared-row        `record.py prepared`: status prepared, the prepared notes,
                        applied_at NULL.
  6 language-gate       with JOBAPPLY_POSTING_LANGUAGES=en and NO stamp: exit 3,
                        nothing written. Then a pass stamp written by
                        `job_language.py --job-id` lets the same write through.
  7 blocklist           a company on the blocklist: exit 3, nothing written.
  8 no-data-root        record.py without JOBAPPLY_DATA: exit 2, no database guessed.
  9 daily-limit         (throwaway root only) DAILY_APPLY_CAP set to one above the
                        applications already counted: the next pending is written,
                        the one after is refused — exit 3, a `LIMIT REACHED` line,
                        nothing written — and `applied` still finalises the pending
                        row while the count sits AT the limit. Skipped (SKIP line)
                        with --data: it would have to edit the real run_config.txt.

Then CLEANUP: `PASS cleanup — N test rows removed, count back to M` — the exact
prefix rows deleted, the table count verified against the value captured before
step 1, this run's stamp files removed, and in default mode the temp data root
deleted.

Two modes:

  python3 record_check.py              DEFAULT: builds a THROWAWAY data root in the
                                       system temp dir — a fresh applications.db
                                       from schema.sql and a temp profile.yaml with
                                       one test blocklist entry — runs all 9 steps
                                       and cleanup, then deletes the temp root.
                                       No real data is touched.

  python3 record_check.py --data DIR   Runs the same steps against DIR's REAL
                                       applications.db. Before anything else it
                                       REFUSES (rc 1, nothing run, nothing written)
                                       if any `selftest-%` row already exists — a
                                       previous check never cleaned up. Otherwise it
                                       first takes a backup copy of the DB into
                                       `<DIR>/backups/record_check_<ts>.db` (plus
                                       any -wal/-shm siblings) and prints where.
                                       The profile-dependent steps (language-gate,
                                       blocklist) run only if `<DIR>/profile.yaml`
                                       exists, and skip with a `SKIP` line
                                       otherwise; the blocklist probe uses the
                                       profile's OWN first active entry — this
                                       script NEVER edits the profile. Cleanup
                                       deletes ONLY rows whose job_id starts with
                                       this run's `selftest-<ts>-` prefix and the
                                       exact stamp files it wrote; every other row
                                       must survive untouched. Pointing --data at
                                       a real user's data root is the owner's
                                       decision — test on temp dirs.

  --record PATH   run a different record.py (default: the sibling of this script) —
                  the hook the pytest uses to prove a broken record.py FAILs the
                  check while cleanup still runs.

Safety rails: every application write goes through record.py itself; the only
direct SQL here is the cleanup DELETE, pinned to this run's unique prefix, and
read-only verification queries (`file:...?mode=ro`). Job ids, companies and titles
are unique fake values that cannot collide with real data or with each other
(different company AND title per step, so the duplicate-posting rule can never fire
across our own rows). Nothing secret is ever printed — no keys, no tokens, no
environment dumps. Stdlib only, plain python3.
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

UTC_FMT = "%Y-%m-%d %H:%M:%S"
UTC_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
SELFTEST_PREFIX = "selftest-"

PENDING_NOTES = "pending submit"
PREPARED_NOTES = "prepared, submit-ready (awaiting human submit)"
CLEAN_NOTES = "clean submission"

ENV_STRIP = ("JOBAPPLY_DATA", "JOBAPPLY_POSTING_LANGUAGES", "JOBAPPLY_WORKER",
             "JOBAPPLY_WORKER_MODEL", "JOBAPPLY_ROLE", "JOBAPPLY_APPROVED_JOB", "PYTHONPATH")

# Any English text passes, but job_language returns verdict 'unclear' (which
# db_rules DENIES — fail-closed) for texts it cannot judge decisively; ~100 words
# of plain English with no named language requirement reaches verdict 'pass'.
LANG_JD = """Senior Backend Engineer - Data Platform

We are building the next generation of our data platform and are looking for an
experienced backend engineer to join the platform team. You will design and operate
services that process millions of events per day, own APIs used by web and mobile
clients, and work closely with product engineers to ship features quickly and safely.

What you will do: design, build and operate Python services on AWS; improve the
reliability, observability and performance of our pipelines; review code and mentor
other engineers.

What we look for: five or more years of backend engineering experience, strong
Python and SQL skills, and experience with distributed systems and message queues.
"""

LIVE_COUNT_SQL = ("SELECT COUNT(*) FROM applications WHERE "
                  "(status='applied' AND applied_at >= datetime('now','localtime','start of day','utc')) OR "
                  "(status='pending' AND status_updated_at >= datetime('now','localtime','start of day','utc'))")

ROW_JD = ("Record-check self-test job description. Build things with Python and SQL. "
          "Remote-friendly team.")

BLOCKLIST_COMPANY = "RCSelftest Blocked Co"
PROFILE_BLOCKLIST = (
    "job_search:\n"
    "  company_blocklist:\n"
    "    - company: {}\n"
    "      until: \"2099-12-31\"\n"
).format(BLOCKLIST_COMPANY)


# --- small helpers -----------------------------------------------------------

def utc_now():
    return datetime.now(timezone.utc)


def base_env(data_root):
    """The env EXACTLY as the wrappers export it for a worker: the data root,
    rails' role marker, the worker/model stamp — everything else (stale
    JOBAPPLY_* values, PYTHONPATH) stripped so the check is deterministic."""
    env = {k: v for k, v in os.environ.items() if k not in ENV_STRIP}
    env["JOBAPPLY_DATA"] = data_root
    env["JOBAPPLY_ROLE"] = "apply"
    env["JOBAPPLY_WORKER"] = "selftest"
    env["JOBAPPLY_WORKER_MODEL"] = "record-check"
    return env


def run_tool(argv, env):
    return subprocess.run([sys.executable] + list(argv),
                          capture_output=True, text=True, timeout=120, env=env)


def out_of(proc):
    return (proc.stdout or "") + (proc.stderr or "")


def connect_ro(db_path):
    conn = sqlite3.connect("file:{}?mode=ro".format(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_row(db_path, job_id):
    conn = connect_ro(db_path)
    try:
        row = conn.execute("SELECT * FROM applications WHERE job_id=?",
                           (job_id,)).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def count_rows(db_path):
    conn = connect_ro(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
    finally:
        conn.close()


def count_prefix(db_path, pattern):
    conn = connect_ro(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM applications WHERE job_id LIKE ?",
                            (pattern,)).fetchone()[0]
    finally:
        conn.close()


def count_live_today(db_path):
    """The wrapper's live count_used() — what DAILY_APPLY_CAP is compared with."""
    conn = connect_ro(db_path)
    try:
        return conn.execute(LIVE_COUNT_SQL).fetchone()[0]
    finally:
        conn.close()


def limit_note(proc):
    """A refusal by the limits (not by the tool being broken) says so in the FAIL line."""
    for line in out_of(proc).splitlines():
        if line.startswith("LIMIT "):
            return " [the data root's own limit refused it: {}]".format(line.strip())
    return ""


def delete_prefix(db_path, pattern):
    """The ONE direct write of this checker: delete exactly this run's rows."""
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM applications WHERE job_id LIKE ?", (pattern,))
        conn.commit()
        return cur.rowcount
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def row_args(cmd, jd_path, job_id, company, title):
    """The named arguments exactly as the program's step 4.7/4.8 passes them."""
    return [cmd,
            "--job-id", job_id,
            "--url", "https://www.linkedin.com/jobs/view/{}".format(job_id),
            "--title", title,
            "--company", company,
            "--location", "Berlin (remote)",
            "--posted-at", "2 hours ago",
            "--relevance-reason", "record_check self-test row",
            "--cv-file", "Selftest_CV_2026.pdf",
            "--apply-email", "selftest@example.com",
            "--ats-host", "example.com",
            "--extra-questions", "none asked",
            "--jd-file", jd_path]


def first_active_blocklist_company(profile_path):
    """The data root profile's OWN first active blocklist entry (never edited
    here) — None when the profile has no usable entry. Reuses rails' reader so
    the parsing matches the guard's exactly."""
    try:
        import db_rules  # sibling module, sys.path[0] is this script's dir
    except ImportError:
        return None
    today = utc_now().strftime("%Y-%m-%d")
    for entry in db_rules.load_blocklist_entries(profile_path):
        until = (entry.get("until") or "").strip()
        if until and until < today:
            continue  # expired entry — the rules themselves drop it
        company = entry.get("company")
        if company:
            return company
    return None


class Report:
    """PASS/FAIL/SKIP lines + the summary; a skip counts as neither."""

    def __init__(self):
        self.passed = 0
        self.failed = 0

    def result(self, ok, step, what):
        print("{} {} — {}".format("PASS" if ok else "FAIL", step, what))
        if ok:
            self.passed += 1
        else:
            self.failed += 1

    def skip(self, step, what):
        print("SKIP {} — {}".format(step, what))

    def summary(self):
        print("record_check: {} passed, {} failed".format(self.passed, self.failed))
        return 0 if self.failed == 0 else 1


# --- the check ---------------------------------------------------------------

def run_check(report, record_path, jl_path, schema_path,
              data_root, db_path, profile_path, profile_present, temp_mode):
    now = utc_now()
    prefix = SELFTEST_PREFIX + now.strftime("%Y%m%d-%H%M%S") + "-"
    pattern = prefix + "%"
    ids = {name: prefix + name for name in
           ("pending", "nopending", "prepared", "lang", "block", "nodata",
            "limit_a", "limit_b")}
    env = base_env(data_root)
    stamp_paths = []

    work_dir = tempfile.mkdtemp(prefix="record_check_work_")
    temp_root = data_root if temp_mode else None
    try:
        jd_path = os.path.join(work_dir, "jd.txt")
        lang_jd_path = os.path.join(work_dir, "jd_lang.txt")
        with open(jd_path, "w", encoding="utf-8") as fh:
            fh.write(ROW_JD)
        with open(lang_jd_path, "w", encoding="utf-8") as fh:
            fh.write(LANG_JD)

        start_count = count_rows(db_path)

        # 1. pending — the row exists with exactly the promised columns.
        co, ti = "RCSelftest Pending Co", "Selftest Pending Engineer"
        proc = run_tool([record_path] + row_args("pending", jd_path, ids["pending"], co, ti), env)
        row = fetch_row(db_path, ids["pending"]) if proc.returncode == 0 else None
        ok = (proc.returncode == 0 and row is not None
              and row["status"] == "pending" and row["notes"] == PENDING_NOTES
              and row["applied_at"] is None and row["outcome"] is None
              and row["outcome_at"] is None
              and row["url"] == "https://www.linkedin.com/jobs/view/{}".format(ids["pending"])
              and row["title"] == ti and row["company"] == co
              and row["location"] == "Berlin (remote)" and row["relevance"] == "pass"
              and row["cv_file"] == "Selftest_CV_2026.pdf"
              and row["apply_email"] == "selftest@example.com"
              and row["ats_host"] == "example.com"
              and row["job_description"] == ROW_JD
              and row["worker"] == "selftest" and row["model"] == "record-check"
              and UTC_STAMP_RE.match(row["first_seen"] or "")
              and UTC_STAMP_RE.match(row["status_updated_at"] or "")
              and count_rows(db_path) == start_count + 1)
        report.result(ok, "pending-row",
                      "pending writes one row — status pending, applied_at/outcome NULL, worker/model from the env"
                      + ("" if ok else limit_note(proc)))

        # 2. the same job pending again — exit 3, nothing added.
        proc = run_tool([record_path] + row_args("pending", jd_path, ids["pending"], co, ti), env)
        out = out_of(proc)
        ok = (proc.returncode == 3
              and ("GUARD BLOCKED" in out or "dedup violation" in out)
              and count_rows(db_path) == start_count + 1)
        report.result(ok, "duplicate-denied", "same job pending again — exit 3, nothing added")

        # 3. applied — the pending row becomes applied with applied_at set.
        proc = run_tool([record_path, "applied", "--job-id", ids["pending"]], env)
        row = fetch_row(db_path, ids["pending"]) if proc.returncode == 0 else None
        ok = (proc.returncode == 0 and row is not None
              and row["status"] == "applied"
              and UTC_STAMP_RE.match(row["applied_at"] or "")
              and row["outcome"] == "no_response" and row["outcome_at"]
              and row["notes"] == CLEAN_NOTES)
        report.result(ok, "applied-finalise",
                      "applied finalises the pending row — status applied, applied_at set, F-4 baseline")

        # 4. applied with no pending row — exit 4, nothing written.
        proc = run_tool([record_path, "applied", "--job-id", ids["nopending"]], env)
        out = out_of(proc)
        ok = (proc.returncode == 4 and "no pending row" in out
              and count_rows(db_path) == start_count + 1)
        report.result(ok, "applied-no-pending", "applied with no pending row — exit 4, nothing written")

        # 5. prepared — its own job id, company AND title (rule 6 must never fire
        #    across our own rows, even on a data root with the knobs ON).
        co, ti = "RCSelftest Prepared Co", "Selftest Prepared Engineer"
        proc = run_tool([record_path] + row_args("prepared", jd_path, ids["prepared"], co, ti), env)
        row = fetch_row(db_path, ids["prepared"]) if proc.returncode == 0 else None
        ok = (proc.returncode == 0 and row is not None
              and row["status"] == "prepared" and row["notes"] == PREPARED_NOTES
              and row["applied_at"] is None and row["outcome"] == "no_response"
              and row["outcome_at"]
              and count_rows(db_path) == start_count + 2)
        report.result(ok, "prepared-row", "prepared writes the submit-ready row — status prepared, applied_at NULL"
                      + ("" if ok else limit_note(proc)))

        # 6. the language gate — profile-dependent on --data (SKIP without one).
        if not profile_present:
            report.skip("language-gate",
                        "no profile.yaml in the data root (the wrapper's posting-languages setting lives there); step skipped")
        else:
            env_lang = dict(env)
            env_lang["JOBAPPLY_POSTING_LANGUAGES"] = "en"
            co, ti = "RCSelftest Lang Co", "Selftest Language Engineer"
            args = row_args("pending", lang_jd_path, ids["lang"], co, ti)
            stamp_path = os.path.join(data_root, "output", "lang_checks",
                                      "{}.json".format(ids["lang"]))
            stamp_paths.append(stamp_path)
            proc = run_tool([record_path] + args, env_lang)
            no_stamp_ok = (proc.returncode == 3 and "language check" in out_of(proc)
                           and count_rows(db_path) == start_count + 2)
            proc = run_tool([jl_path, "--jd-file", lang_jd_path,
                             "--allowed", "en", "--job-id", ids["lang"]], env)
            stamp_ok = proc.returncode == 0 and os.path.isfile(stamp_path)
            verdict_ok = False
            if stamp_ok:
                try:
                    with open(stamp_path, encoding="utf-8") as fh:
                        verdict_ok = json.load(fh).get("verdict") == "pass"
                except Exception:
                    verdict_ok = False
            proc = run_tool([record_path] + args, env_lang)
            row = fetch_row(db_path, ids["lang"]) if proc.returncode == 0 else None
            with_stamp_ok = (proc.returncode == 0 and row is not None
                             and row["status"] == "pending"
                             and count_rows(db_path) == start_count + 3)
            report.result(no_stamp_ok and stamp_ok and verdict_ok and with_stamp_ok,
                          "language-gate",
                          "no stamp: exit 3, nothing written; pass stamp via job_language.py --job-id: allowed")

        # 7. the blocklist — profile-dependent on --data (SKIP without one);
        #    this script never edits a profile it did not create.
        if not profile_present:
            report.skip("blocklist", "no profile.yaml in the data root; step skipped")
        else:
            if temp_mode:
                with open(profile_path, "w", encoding="utf-8") as fh:
                    fh.write(PROFILE_BLOCKLIST)
                company = BLOCKLIST_COMPANY
                strict = True   # our own temp profile — the deny MUST be the blocklist
            else:
                company = first_active_blocklist_company(profile_path)
                strict = False  # a real profile may trip another rule first; rc 3 is the contract
            if not company:
                report.skip("blocklist",
                            "the data root's profile has no active blocklist entry; step skipped")
            else:
                proc = run_tool([record_path] + row_args("pending", jd_path, ids["block"],
                                                         company, "Selftest Blocklist Engineer"), env)
                out = out_of(proc)
                ok = proc.returncode == 3 and count_rows(db_path) == start_count + 3
                if strict:
                    ok = ok and "BLOCKLIST" in out
                report.result(ok, "blocklist", "blocklisted company denied — exit 3, nothing written")

        # 8. no JOBAPPLY_DATA — exit 2, never guess a database. The invariant is
        #    local (this call changes nothing), so the step holds on every path —
        #    including --data runs where the skipped steps added no rows.
        env_none = dict(env)
        env_none.pop("JOBAPPLY_DATA", None)
        count_before = count_rows(db_path)
        proc = run_tool([record_path] + row_args("pending", jd_path, ids["nodata"],
                                                 "RCSelftest NoData Co",
                                                 "Selftest NoData Engineer"), env_none)
        out = out_of(proc)
        ok = (proc.returncode == 2 and "JOBAPPLY_DATA" in out
              and count_rows(db_path) == count_before)
        report.result(ok, "no-data-root", "missing JOBAPPLY_DATA — exit 2, no database guessed")

        # 9. the daily limit — throwaway root only (it sets DAILY_APPLY_CAP itself; a real
        #    data root's run_config.txt is never edited). Cap = what is counted now + 1:
        #    one more pending fits, the next is refused, and `applied` still finalises.
        if not temp_mode:
            report.skip("daily-limit",
                        "needs its own run_config.txt (a real data root's is never edited); step skipped")
        else:
            used = count_live_today(db_path)
            with open(os.path.join(data_root, "run_config.txt"), "w", encoding="utf-8") as fh:
                fh.write("MODE: live\nDAILY_APPLY_CAP: {}\n".format(used + 1))
            rows_before = count_rows(db_path)
            co, ti = "RCSelftest LimitA Co", "Selftest Limit Alpha Engineer"
            proc_a = run_tool([record_path] + row_args("pending", jd_path, ids["limit_a"], co, ti), env)
            fits_ok = (proc_a.returncode == 0
                       and count_rows(db_path) == rows_before + 1
                       and count_live_today(db_path) == used + 1)
            co, ti = "RCSelftest LimitB Co", "Selftest Limit Bravo Engineer"
            proc_b = run_tool([record_path] + row_args("pending", jd_path, ids["limit_b"], co, ti), env)
            refused_ok = (proc_b.returncode == 3 and "LIMIT REACHED" in out_of(proc_b)
                          and fetch_row(db_path, ids["limit_b"]) is None
                          and count_rows(db_path) == rows_before + 1)
            proc_f = run_tool([record_path, "applied", "--job-id", ids["limit_a"]], env)
            row = fetch_row(db_path, ids["limit_a"])
            finalise_ok = (proc_f.returncode == 0 and row is not None
                           and row["status"] == "applied"
                           and count_live_today(db_path) == used + 1)
            report.result(fits_ok and refused_ok and finalise_ok, "daily-limit",
                          "at the limit the next pending is refused — exit 3, LIMIT REACHED, nothing written — "
                          "and applied still finalises the pending row")

        # CLEANUP — delete exactly this run's rows, verify the count, remove the
        # stamps, and in default mode remove the whole temp data root.
        try:
            removed = delete_prefix(db_path, pattern)
            count_after = count_rows(db_path)
            left = count_prefix(db_path, pattern)
            report.result(count_after == start_count and left == 0, "cleanup",
                          "{} test rows removed, count back to {}".format(removed, count_after))
        except Exception as exc:
            report.result(False, "cleanup", "could not delete the test rows ({})".format(exc))
        for path in stamp_paths:
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        if temp_mode:
            try:
                shutil.rmtree(temp_root)
            except OSError as exc:
                report.result(False, "cleanup-temp",
                              "could not remove the temp data root {} ({})".format(temp_root, exc))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if temp_root is not None:
            shutil.rmtree(temp_root, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Self-test for record.py (pending / applied / prepared, the "
                    "suppression rules, the language stamp) with built-in cleanup. "
                    "Default: a throwaway temp data root. --data DIR: the same steps "
                    "against DIR's real applications.db, backed up first, only its "
                    "own selftest-* rows touched.")
    ap.add_argument("--data", metavar="DIR", default=None,
                    help="run against the applications.db in this existing data root "
                         "(backs it up to DIR/backups/ first; the owner decides when "
                         "to point this at a real user's root)")
    ap.add_argument("--record", metavar="PATH", default=None,
                    help="path to the record.py under test (default: beside this "
                         "script) — lets a test point at a broken stub")
    args = ap.parse_args(argv)

    here = os.path.dirname(os.path.abspath(__file__))
    record_path = os.path.abspath(args.record) if args.record else os.path.join(here, "record.py")
    jl_path = os.path.join(here, "job_language.py")
    schema_path = os.path.join(here, "schema.sql")

    report = Report()
    ts = utc_now().strftime("%Y%m%d-%H%M%S")

    if args.data:
        data_root = os.path.abspath(args.data)
        db_path = os.path.join(data_root, "applications.db")
        if not os.path.isfile(db_path):
            report.result(False, "setup",
                          "no applications.db in {} — nothing to check".format(data_root))
            return report.summary()
        # Refuse BEFORE anything else — a previous check that never cleaned up
        # must stop us, and a refusal must not even leave a backup behind.
        leftover = count_prefix(db_path, SELFTEST_PREFIX + "%")
        if leftover:
            report.result(False, "setup",
                          "refusing — {} leftover selftest-* row(s) already in {} "
                          "(a previous record_check never cleaned up); nothing run, "
                          "nothing written".format(leftover, db_path))
            return report.summary()
        backups_dir = os.path.join(data_root, "backups")
        os.makedirs(backups_dir, exist_ok=True)
        backup_path = os.path.join(backups_dir, "record_check_{}.db".format(ts))
        shutil.copy2(db_path, backup_path)
        for ext in ("-wal", "-shm"):
            if os.path.exists(db_path + ext):
                shutil.copy2(db_path + ext, backup_path + ext)
        print("backup: {}".format(backup_path))
        profile_path = os.path.join(data_root, "profile.yaml")
        profile_present = os.path.isfile(profile_path)
        print("root: {}".format(data_root))
        run_check(report, record_path, jl_path, schema_path,
                  data_root, db_path, profile_path, profile_present, temp_mode=False)
        return report.summary()

    temp_root = tempfile.mkdtemp(prefix="record_check_root_")
    db_path = os.path.join(temp_root, "applications.db")
    conn = sqlite3.connect(db_path)
    try:
        with open(schema_path, encoding="utf-8") as fh:
            conn.executescript(fh.read())
        conn.commit()
    finally:
        conn.close()
    # CAP-001: record.py refuses without a readable DAILY_APPLY_CAP (missing = 0, like the
    # wrapper) — the throwaway root carries a roomy one; step 9 lowers it on purpose.
    with open(os.path.join(temp_root, "run_config.txt"), "w", encoding="utf-8") as fh:
        fh.write("MODE: live\nDAILY_APPLY_CAP: 50\n")
    print("root: {} (throwaway — removed at the end)".format(temp_root))
    run_check(report, record_path, jl_path, schema_path,
              temp_root, db_path,
              os.path.join(temp_root, "profile.yaml"), profile_present=True,
              temp_mode=True)
    return report.summary()


if __name__ == "__main__":
    sys.exit(main())
