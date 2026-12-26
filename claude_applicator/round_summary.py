#!/usr/bin/env python3
"""round_summary.py — ANY-USER-001 C5: the rounds ledger, <data root>/output/rounds.jsonl.

  write  --ts TS --rc N [--log F] [--run-log F ...] [--code C]
         one line per round (idempotent per ts), from run_scheduled.sh's EXIT trap
  missed JSON: was the last scheduled round missed?
  last   JSON: the newest round ({} when there is none)

A round that was killed wrote no ledger line; `last` and `missed` still see it through its
wrapper log. Only counts, codes and fixed sentences are written — never job, company or
profile data. Never raises and always exits 0: a broken ledger must not break a round.
Stdlib only, Python 3.9+.
"""
import argparse
import datetime
import json
import os
import plistlib
import pwd
import re
import signal
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GRACE = datetime.timedelta(minutes=90)     # a scheduled round counts as missed after this
EARLY = datetime.timedelta(minutes=5)      # launchd may fire a little early
TIMEOUT_S = 20                             # the whole command, so the EXIT trap is bounded

# The closed list of round codes: code -> the plain sentence shown to the user. telemetry.py
# sends the code (never a health note, which can hold AI text).
CODES = {
    "ok": "The round finished.",
    "no_match": "No job matched this time.",
    "daily_cap": "The daily application limit was already reached.",
    "round_limit": "The limit for one round was reached.",
    "no_searches": "No job search is switched on.",
    "lock_held": "Skipped because another round was still running.",
    "signed_out": "You are signed out of LinkedIn. Sign in under Connections, then press Run now.",
    "chrome_unreachable": "The browser could not be reached, so nothing was searched.",
    "chrome_failed": "Google Chrome could not be started.",
    "setup_incomplete": "The setup is not complete, so the round could not start.",
    "search_settings": "Your job searches could not be read. Check them in your profile.",
    "search_incomplete": "A search did not finish.",
    "red_flag": "LinkedIn asked for a check or showed a warning, so the round stopped.",
    "cleanup_failed": "An unfinished application could not be cleaned up. Please check your list.",
    "ai_unreachable": "The AI could not be reached.",
    "ai_unavailable": "The AI provider stopped answering.",
    "ai_auth": "The AI provider did not accept your key or login.",
    "refresh_failed": "Your saved settings could not be refreshed. Open Profile and press Save.",
    "browser_test_failed": "The browser tool did not work, so the round did not start.",
    "browser_tool": "The browser tool stopped working, so the round stopped.",
    "click_failed": "Clicks on the page stopped working, so the round stopped.",
    "cv_not_ready": "Your CV was not ready.",
    "time_limit": "The round reached its time limit and stopped.",
    "user_stop": "You stopped this run.",
    "crashed": "The round ended unexpectedly.",
    "error": "The round did not finish cleanly.",
}

# rc -> code for the stops the wrapper numbers (69 and 68 are refined from the note below).
RC_CODES = {65: "ai_unreachable", 66: "refresh_failed", 67: "browser_test_failed",
            68: "browser_tool", 69: "ai_unavailable", 70: "cv_not_ready",
            71: "time_limit", 72: "signed_out", 74: "user_stop"}

# ANY-USER-001 C2: the closed list of skip codes.
SKIP_CODES = ("already_applied", "duplicate_posting", "blocklist", "cooldown",
              "active_pipeline", "ghost", "title_excluded", "role_mismatch", "level",
              "location", "language", "no_answer", "letter_review", "account_required",
              "captcha", "unreadable", "closed", "submit_failed", "other")
# Run-log `skipped_<x>` words that are not spelled like their code.
SKIP_ALIASES = {"reapply_cooldown": "cooldown", "writer_review": "letter_review",
                "external": "captcha"}


def code_for(rc, note="", crashed=False, red_flag=False, incomplete=False,
             unreachable=False, daily_cap=False, round_limit=False, no_searches=False,
             acted=False):
    """The one code for a round, from its rc, its health note and what its logs say. The
    note is only matched against the wrapper's own fixed wordings, never passed on."""
    note = note or ""
    if crashed:
        return "crashed"
    if rc == 69 and "refused the credentials" in note:
        return "ai_auth"
    if rc == 68 and "clicks failed" in note:
        return "click_failed"
    if rc == 67 and unreachable:   # the login check found no browser; the self-test never ran
        return "chrome_unreachable"
    if rc in RC_CODES:
        return RC_CODES[rc]
    if red_flag:
        return "red_flag"
    if rc != 0:
        if note.startswith("launch_chrome.sh failed"):
            return "chrome_failed"
        if note.startswith("query plan failed"):
            return "search_settings"
        if note.startswith("pending-row reconcile failed"):
            return "cleanup_failed"
        return "search_incomplete" if incomplete else "error"
    if unreachable:
        return "chrome_unreachable"
    if acted:
        return "ok"
    if daily_cap:
        return "daily_cap"
    if round_limit:
        return "round_limit"
    return "no_searches" if no_searches else "no_match"


# RESULT-001: what the round really achieved, separate from its exit code. Home, the health
# check and telemetry all read this one value from the ledger.
#   completed     every planned search ran, or a limit was reached after work was done
#   no_match      every planned search ran and no job fitted
#   blocked       no search started
#   partial       some searches ran, others did not
#   needs_review  a Submit was clicked and no confirmation was found
#   failed        it broke before anything was finished
#   stopped       the user pressed Stop
#   skipped       another round was running
#   unknown       the evidence is missing
OUTCOMES = ("completed", "no_match", "blocked", "partial", "needs_review", "failed",
            "stopped", "skipped", "unknown")
LIMITS = ("daily_cap", "round_limit")


def outcome_for(code, rc, acted, started, done, planned, unresolved, limit_hit=False):
    if code == "lock_held":
        return "skipped"
    if unresolved:
        return "needs_review"
    if code == "user_stop":
        return "unknown" if unresolved is None else "stopped"
    if not started and not acted:
        if rc == 0 and code in ("ok", "no_match") and not planned:
            return "unknown"                       # no plan and no search in the log
        return "blocked" if rc == 0 or code in RC_CODES.values() else "failed"
    if rc == 0 and code != "red_flag":
        if limit_hit or (planned and done >= planned):
            return "completed" if acted or limit_hit else "no_match"
        if not planned:
            return "unknown"
        return "partial"
    return "partial" if acted or done else "failed"


def status_for(code, rc, applied, prepared):
    if applied:
        return "applied"
    if prepared:
        return "prepared"
    if rc == 72:
        return "signed_out"
    if code == "lock_held":
        return "skipped"
    if code in ("time_limit", "red_flag", "user_stop"):
        return "stopped"
    if code == "crashed" or rc != 0:
        return "failed"
    return "nothing_found"


# ------------------------------------------------------------------ reading ----

def data_root(arg=None):
    return arg or os.environ.get("JOBAPPLY_DATA") or HERE


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (OSError, TypeError):
        return ""


def _json_lines(path):
    out = []
    for line in _read(path).splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def ledger_path(root):
    return os.path.join(root, "output", "rounds.jsonl")


def ledger(root):
    return [r for r in _json_lines(ledger_path(root)) if isinstance(r.get("ts"), str)]


def ledger_entry(root, ts):
    for rec in ledger(root):
        if rec["ts"] == ts:
            return rec
    return None


def parse_ts(ts):
    try:
        return datetime.datetime.strptime(ts, "%Y%m%d_%H%M%S")
    except (TypeError, ValueError):
        return None


def log_stamps(root):
    """{ts: path} of the wrapper logs."""
    out = {}
    folder = os.path.join(root, "output")
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        m = re.match(r"^scheduled_(\d{8}_\d{6})\.log$", name)
        if m:
            out[m.group(1)] = os.path.join(folder, name)
    return out


def round_running(root):
    try:
        pid = int(_read(os.path.join(root, "output", ".apply.lock", "pid")).strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ValueError, OSError, OverflowError):
        return False
    return True


def knob(root, name):
    m = re.search(r"^%s:[ \t]*([^#\s]*)" % re.escape(name),
                  _read(os.path.join(root, "run_config.txt")), re.M)
    return m.group(1) if m else ""


def health_verdict(root, started):
    """(rc, note) of the health line THIS round wrote, or None when it wrote none."""
    try:
        h = json.loads(_read(os.path.join(root, "output", "health_status.json")))["apply"]
        end, start, rc = h.get("last_end") or "", h.get("last_start") or "", h.get("last_rc")
        note = h.get("note") or ""
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if (not isinstance(rc, int) or end < started or (start and end < start)
            or note.startswith("skipped: lock held")):   # another run's line, not ours
        return None
    return rc, note


def db_counts(root, started, ended):
    """(applied, prepared) rows of this round. The DB stores UTC; the ledger is local."""
    db = os.path.join(root, "applications.db")
    if not os.path.isfile(db):
        return 0, 0

    def utc(moment):
        return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    window = (utc(started), utc(ended + datetime.timedelta(seconds=1)))
    try:
        con = sqlite3.connect("file:{}?mode=ro".format(db), uri=True, timeout=5)
        try:
            applied = con.execute(
                "SELECT COUNT(*) FROM applications WHERE status='applied' "
                "AND applied_at >= ? AND applied_at <= ?", window).fetchone()[0]
            prepared = con.execute(
                "SELECT COUNT(*) FROM applications WHERE status='prepared' "
                "AND status_updated_at >= ? AND status_updated_at <= ?", window).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return 0, 0
    return applied, prepared


def unresolved_count(root, started, ended):
    """Applications of this round whose Submit was clicked but never confirmed. None = the
    database could not be read, which is not the same as zero."""
    db = os.path.join(root, "applications.db")
    if not os.path.isfile(db):
        return None

    def utc(moment):
        return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    try:
        con = sqlite3.connect("file:{}?mode=ro".format(db), uri=True, timeout=5)
        try:
            return con.execute(
                "SELECT COUNT(*) FROM applications WHERE status='pending' "
                "AND status_updated_at >= ? AND status_updated_at <= ?",
                (utc(started), utc(ended + datetime.timedelta(seconds=1)))).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def skip_counts(root, ts, run_text):
    """(seen or None, {code: n}) — from the decisions ledger (C2) when this round has lines
    there, otherwise from the `skipped_*` lines of the run log."""
    decisions = {}
    path = os.path.join(root, "output", "decisions", "decisions.jsonl")
    for i, item in enumerate(_json_lines(path)):
        if item.get("round") == ts:
            decisions[str(item.get("job_id") or "line-%d" % i)] = item
    skipped = {}
    if decisions:
        for item in decisions.values():
            if item.get("verdict") == "skip":
                code = item.get("code") if item.get("code") in SKIP_CODES else "other"
                skipped[code] = skipped.get(code, 0) + 1
        return len(decisions), skipped
    for line in run_text.splitlines():
        m = re.search(r"\bskipped_([a-z_]+)", line)
        if m:
            word = m.group(1).rstrip("_")
            code = SKIP_ALIASES.get(word, word if word in SKIP_CODES else "other")
            skipped[code] = skipped.get(code, 0) + 1
    return None, skipped


# ------------------------------------------------------------------ building ----

def build(root, ts, rc=None, log=None, run_logs=(), code=None, ended=None, kind="scheduled"):
    """One round's record. rc None = a round that left only its log behind."""
    ended = (ended or datetime.datetime.now()).replace(microsecond=0)
    started = parse_ts(ts) or ended
    started_iso = started.isoformat()
    log_text = _read(log) if log else ""
    paths, run_text = set(), ""
    for path in run_logs:
        real = os.path.realpath(path)
        if real not in paths:
            paths.add(real)
            run_text += _read(path) + "\n"

    verdict = health_verdict(root, started_iso)
    crashed, note = False, ""
    if code == "lock_held" or "[lock] another apply run is live" in log_text:
        code, rc = "lock_held", 0
    elif verdict:
        rc, note = verdict
    elif not code:
        if rc is None and "[done] scheduled run complete" in log_text:
            rc = 0
        else:
            crashed = True
            rc = 1 if rc is None else rc

    applied, prepared, seen, skipped, unresolved = 0, 0, 0, {}, 0
    if code != "lock_held":   # the rows in this window belong to the round that held the lock
        applied, prepared = db_counts(root, started, ended)
        unresolved = unresolved_count(root, started, ended)
        seen, skipped = skip_counts(root, ts, run_text)
        if seen is None:
            seen = sum(skipped.values()) + applied + prepared

    if not code:
        code = code_for(
            rc, note, crashed=crashed,
            red_flag=bool(re.search(r"^RED FLAG(?!: BROWSER_)", run_text, re.M)
                          or "] RED FLAG found" in log_text),
            incomplete="ended without a COMPLETE marker" in log_text,
            unreachable="SKIPPED routine — browser not logged in (UNREACHABLE" in log_text,
            daily_cap="daily cap reached" in log_text or "daily cap reached" in run_text
            or bool(re.search(r"^PREFLIGHT STOP", run_text, re.M)),
            round_limit="round limit reached" in log_text,
            no_searches="no searches switched on" in log_text,
            acted=bool(applied or prepared))

    launched = re.findall(r"^\[3\] query #(\d+) \(\d+/(\d+)\) attempt", log_text, re.M)
    plan = re.search(r"^\[3\] plan: (\d+) searches", log_text, re.M)
    planned = int(plan.group(1)) if plan else max([int(n) for _q, n in launched] or [0])
    begun = {q for q, _n in launched}
    done = set(re.findall(r"QUERY #(\d+) COMPLETE", run_text))
    costs = re.findall(r"^\[q\d+\.a\d+ \$([0-9]+(?:\.[0-9]+)?)", log_text, re.M)
    return {
        "v": 1, "ts": ts, "started_at": started_iso, "ended_at": ended.isoformat(),
        "kind": kind, "mode": knob(root, "MODE"), "rc": rc,
        "status": status_for(code, rc, applied, prepared),
        "code": code, "reason": CODES.get(code, CODES["error"]),
        "applied": applied, "prepared": prepared, "seen": seen, "skipped": skipped,
        "outcome": outcome_for(code, rc, bool(applied or prepared), len(begun), len(done), planned,
                               unresolved, "daily cap reached" in log_text + run_text
                               or "round limit reached" in log_text),
        "unresolved": unresolved,
        "queries_done": len(done), "queries_started": len(begun), "queries_planned": planned,
        "cost_usd": round(sum(float(c) for c in costs), 4),
    }


def append(root, record):
    """Appends the line unless this ts is already there. Returns True when written."""
    if ledger_entry(root, record["ts"]):
        return False
    path = ledger_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    old = _read(path)
    if old and not old.endswith("\n"):   # a half-written earlier line must not eat this one
        line = "\n" + line
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
    return True


def newest_round(root):
    """The newest round: a ledger line, or a finished wrapper log that never got one."""
    records = ledger(root)
    best = max(records, key=lambda r: r["ts"]) if records else None
    known = {r["ts"] for r in records}
    logs = log_stamps(root)
    orphans = sorted(ts for ts in logs if ts not in known)
    if orphans and round_running(root):
        orphans.pop()                    # the round that is running right now
    if orphans and (best is None or orphans[-1] > best["ts"]):
        ts = orphans[-1]
        try:
            ended = datetime.datetime.fromtimestamp(os.path.getmtime(logs[ts]))
        except OSError:
            ended = None
        best = build(root, ts, log=logs[ts], ended=ended, run_logs=[
            os.path.join(root, "output", "run_%s.log" % ts),
            os.path.join(HERE, "output", "run_%s.log" % ts)])
    return best or {}


# ------------------------------------------------------------------ missed ----

def default_plist():
    """Where the installed schedule keeps its time: this user's LaunchAgent (the label
    setup.sh --schedule gives the round, the same one check_health.sh asks launchd about)."""
    user = os.environ.get("JOBAPPLY_USER") or ""
    label = "com.%s.jobapply%s" % (pwd.getpwuid(os.getuid()).pw_name,
                                   "-" + user if user else "")
    return label, os.path.expanduser("~/Library/LaunchAgents/%s.plist" % label)


def schedule_times(path):
    """[(hour, minute)] of a schedule plist. Its header comment contains `--`, which strict
    XML parsers refuse, so comments are removed first."""
    try:
        with open(path, "rb") as fh:
            data = plistlib.loads(re.sub(rb"<!--.*?-->", b"", fh.read(), flags=re.S))
        entries = data["StartCalendarInterval"]
        entries = entries if isinstance(entries, list) else [entries]
        times = [(int(e["Hour"]), int(e.get("Minute", 0))) for e in entries]
        return [(h, m) for h, m in times if 0 <= h < 24 and 0 <= m < 60]
    except Exception:
        return []


def not_loaded(label):
    """True only for launchd's plain "could not find service" (113), as check_health.sh."""
    try:
        return subprocess.run(["launchctl", "print", "gui/%d/%s" % (os.getuid(), label)],
                              capture_output=True, timeout=5).returncode == 113
    except (OSError, subprocess.SubprocessError):
        return False


def _output(*cmd):
    try:
        return subprocess.run(list(cmd), capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


def boot_time():
    m = re.search(r"\bsec = (\d+)", _output("sysctl", "-n", "kern.boottime"))
    return datetime.datetime.fromtimestamp(int(m.group(1))) if m else None


def login_time(now):
    """When the person now at the Mac signed in (`who`, the console line), or None."""
    name = pwd.getpwuid(os.getuid()).pw_name
    m = re.search(r"^%s\s+console\s+(\w{3}\s+\d+\s+\d\d:\d\d)" % re.escape(name),
                  _output("who"), re.M)
    if not m:
        return None
    try:
        when = datetime.datetime.strptime("%d %s" % (now.year, m.group(1)), "%Y %b %d %H:%M")
    except ValueError:
        return None
    return when.replace(year=now.year - 1) if when > now else when


def missed(root, plist=None, now=None, boot=None, login=None):
    now = now or datetime.datetime.now()
    stamps = [r["ts"] for r in ledger(root)] + list(log_stamps(root))
    last = parse_ts(max(stamps)) if stamps else None
    out = {"missed": False, "expected_at": None,
           "last_round_at": last.isoformat() if last else None, "why": "", "why_code": ""}
    if plist is None:
        label, plist = default_plist()
        if not_loaded(label):
            return out
    times = schedule_times(plist)
    if not times:
        return out
    limit = now - GRACE
    expected = max(t for h, m in times for day in (0, 1)
                   for t in [(limit - datetime.timedelta(days=day)).replace(
                       hour=h, minute=m, second=0, microsecond=0)] if t <= limit)
    out["expected_at"] = expected.isoformat()
    try:
        installed = datetime.datetime.fromtimestamp(os.path.getmtime(plist))
    except OSError:
        return out
    if (installed > expected                      # scheduled (or changed) after that time
            or (last and last >= expected - EARLY) or round_running(root)):
        return out
    slack = expected + datetime.timedelta(minutes=1)
    boot = boot or boot_time()
    login = login or login_time(now)
    out["missed"] = True
    if boot and boot > slack:
        out["why_code"] = "mac_off"
        out["why"] = "The Mac was started after the scheduled time, so it was off or restarting."
    elif login and login > slack:
        out["why_code"] = "not_signed_in"
        out["why"] = "Nobody was signed in to the Mac at the scheduled time."
    else:
        out["why_code"] = out["why"] = "unknown"
    return out


# ------------------------------------------------------------------ command ----

def _when(text):
    return datetime.datetime.fromisoformat(text) if text else None


def _give_up(signum, frame):
    raise TimeoutError("round summary took too long")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("write")
    w.add_argument("--ts", required=True)
    w.add_argument("--rc", type=int, required=True)
    w.add_argument("--log")
    w.add_argument("--run-log", action="append", default=[])
    w.add_argument("--code", choices=sorted(CODES))
    w.add_argument("--data")
    m = sub.add_parser("missed")
    m.add_argument("--data")
    m.add_argument("--plist")
    m.add_argument("--now")
    m.add_argument("--boot-time")
    m.add_argument("--login-time")
    sub.add_parser("last").add_argument("--data")
    args = p.parse_args(argv)
    try:
        signal.signal(signal.SIGALRM, _give_up)
        signal.alarm(TIMEOUT_S)
        root = data_root(args.data)
        if args.cmd == "write":
            trigger = os.environ.get("JOBAPPLY_TRIGGER")
            record = build(root, args.ts, rc=args.rc, log=args.log, run_logs=args.run_log,
                           code=args.code,
                           kind=trigger if trigger in ("manual", "test") else "scheduled")
            if append(root, record):
                print("[summary] {}: {}".format(record["status"], record["reason"]))
        elif args.cmd == "missed":
            print(json.dumps(missed(root, args.plist, _when(args.now),
                                    _when(args.boot_time), _when(args.login_time))))
        else:
            print(json.dumps(newest_round(root)))
    except Exception as exc:  # never let the summary break its caller
        print("[summary] skipped ({})".format(type(exc).__name__), file=sys.stderr)
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
