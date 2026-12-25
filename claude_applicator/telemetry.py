#!/usr/bin/env python3
"""telemetry.py — MONITOR-001 (owner pick 2026-12-16: PostHog, EU cloud).

After every round the wrapper (run_scheduled.sh, from its EXIT trap) calls
    python3 telemetry.py round --log <scheduled_TS.log> --ts <TS> [--rc <trap rc>]
and this sends ONE event `round_finished` to the owner's PostHog project: who (user name +
a random install id), which versions, when, the result code, its status and stop code (a
closed list — never a health note or other AI text), the counts of this round (applied /
prepared / seen / skipped per code / searches), the round's AI cost, the mode, the AI worker
and model, and whether it was the schedule, "Run now" or a test. check_health.sh sends
`round_missed` once per missed night. The app (app/lib/usage_reports.py) sends `user_created`,
`setup_step_done` and `app_opened` (at most one a day) through the `app` command. Every event
says how many minutes after the user's creation it happened, so "created -> first run" can be
read directly. docs/cm/telemetry/WHAT_IS_SENT.md lists it all.

Rules (MONITOR-001):
  - the person is "<app user>@<install id>"; its PostHog profile also carries the profile's
    full name and email (identity: block of profile.yaml; owner pick 2026-12-16);
  - never keys, the CV, form contents or the answer bank — only the fields above; every
    string is scrubbed of key shapes AND of the user's own stored key values before sending;
  - `TELEMETRY: off` in the user's run_config.txt → nothing leaves the Mac (and no file is
    touched);
  - best effort: one HTTP request, 8 s timeout, every failure is one log line and exit 0 —
    telemetry never changes a round's result;
  - APP_TEST=1 never sends to the network; tests set JOBAPPLY_TELEMETRY_OUT=<file> and the
    events are appended there as JSON lines instead.

Stdlib only: the wrappers run it with the Mac's python3, outside the app's venv.
The project key in telemetry.json is PostHog's public, write-only "project API key" (it can
send events, never read them) — the same key every web page with PostHog carries.
"""
import argparse
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.request
import uuid

import round_summary

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "telemetry.json")
TIMEOUT_S = 8
SETUP_STEPS = ("cv", "ai", "linkedin", "jobs", "test")   # app/lib/setup_page.py STEP_KEYS
APP_EVENTS = ("user_created", "setup_step_done", "app_opened")

# Key shapes (the leak gate's list) + Z.ai's "<32 hex>.<16>" + PostHog personal keys.
KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"AKIA[A-Z0-9]{16}|AIza[0-9A-Za-z_-]{30,}|xai-[A-Za-z0-9]{20,}|ya29\.[A-Za-z0-9_-]{40,}|"
    r"phx_[A-Za-z0-9]{20,}|[0-9a-f]{32}\.[A-Za-z0-9]{16})\b")


def data_root():
    return os.environ.get("JOBAPPLY_DATA") or HERE


def knob(name, default=""):
    """`KEY: value` from the user's run_config.txt (the wrappers' sed idiom)."""
    path = os.path.join(data_root(), "run_config.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"^%s:\s*([^#]*)" % re.escape(name), line)
                if m:
                    return m.group(1).strip()
    except OSError:
        pass
    return default


def enabled():
    return knob("TELEMETRY", "on").lower() not in ("off", "no", "false", "0")


def stored_key_values():
    """The user's own saved keys (plain entries of <data>/app/keys.json) — scrubbed by value."""
    out = []
    for path in (os.environ.get("WORKER_LIB_KEYS_FILE"),
                 os.path.join(data_root(), "app", "keys.json")):
        if not path:
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                store = json.load(fh)
        except (OSError, ValueError):
            continue
        def walk(o):
            if isinstance(o, dict):
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
            elif isinstance(o, str) and len(o) >= 12:
                out.append(o)
        walk(store)
    return out


def scrub(value, secrets):
    if isinstance(value, dict):
        return {k: scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, secrets) for v in value]
    if isinstance(value, str):
        for s in secrets:
            value = value.replace(s, "[key]")
        return KEY_RE.sub("[key]", value)
    return value


def engine_home():
    return os.environ.get("JOBAPPLY_ENGINE_HOME") or os.path.join(os.path.expanduser("~"), "JobApply")


def install_id():
    """A random id per Mac (never derived from the machine): <engine home>/install_id."""
    path = os.path.join(engine_home(), "install_id")
    try:
        with open(path, encoding="utf-8") as fh:
            v = fh.read().strip()
            if v:
                return v
    except OSError:
        pass
    v = uuid.uuid4().hex[:12]
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(v + "\n")
    except OSError:
        pass
    return v


def user_name():
    return os.environ.get("JOBAPPLY_USER") or "default"


def profile_identity():
    """(full_name, email) from identity: in the user's profile.yaml — owner pick 2026-12-16
    (MONITOR-001 Proposal-1: the owner sees WHO, inside the family circle). A tiny stdlib
    reader that looks at those two keys of that one block and nothing else (the file
    also holds account passwords, which are never read here)."""
    path = os.path.join(data_root(), "profile.yaml")
    name = email = None
    try:
        with open(path, encoding="utf-8") as fh:
            in_identity = False
            for line in fh:
                if re.match(r"^\S", line):
                    in_identity = line.rstrip() == "identity:"
                    continue
                if not in_identity:
                    continue
                m = re.match(r"^\s+(full_name|email):\s*(.*?)\s*$", line)
                if m:
                    v = m.group(2)
                    if len(v) >= 2 and v[0] in "'\"" and v[0] in v[1:]:
                        v = v[1:v.index(v[0], 1)]            # quoted: up to the closing quote
                    else:
                        v = re.sub(r"\s+#.*$", "", v).strip()  # plain: drop an inline comment
                    if m.group(1) == "full_name":
                        name = v or None
                    else:
                        email = v or None
    except OSError:
        pass
    return name, email


def person_props():
    full_name, email = profile_identity()
    props = {"name": full_name or user_name(), "app_user": user_name(), "install_id": install_id()}
    if email:
        props["email"] = email
    return props


def distinct_id():
    return "{}@{}".format(user_name(), install_id())


def user_created_at():
    """When the app created this user (aware, UTC): `created` in user.json, beside the data
    root. Only that one value is read; the file also holds the password's hash."""
    path = os.path.join(os.path.dirname(os.path.abspath(data_root())), "user.json")
    try:
        with open(path, encoding="utf-8") as fh:
            record = json.load(fh)
        if record.get("name") != os.environ.get("JOBAPPLY_USER"):
            return None
        return datetime.datetime.strptime(record["created"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def since_created(moment_iso):
    """{user_created_at, minutes_since_created} for something that happened at `moment_iso`
    (local when it carries no zone). None values when either time is unknown."""
    created = user_created_at()
    minutes = None
    if created:
        try:
            moment = datetime.datetime.fromisoformat(moment_iso).astimezone(datetime.timezone.utc)
            minutes = max(0, int((moment - created).total_seconds() // 60))
        except (TypeError, ValueError):
            pass
    return {"user_created_at": created.isoformat() if created else None,
            "minutes_since_created": minutes}


def versions():
    root = os.path.dirname(HERE)
    out = {"app_version": None, "engine_release": None, "engine_commit": None}
    try:
        with open(os.path.join(root, "tower-version.json"), encoding="utf-8") as fh:
            tv = json.load(fh)
        out["app_version"] = tv.get("version")
        out["engine_commit"] = (tv.get("engine") or "")[:7] or None
    except (OSError, ValueError):
        pass
    try:
        out["engine_release"] = subprocess.run(
            ["git", "-C", root, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def health_apply():
    path = os.path.join(data_root(), "output", "health_status.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("apply") or {}
    except (OSError, ValueError):
        return {}


def round_counts(start_iso):
    """Rows this round touched. The round's start (health_status.json) is LOCAL time; the DB
    stores applied_at / status_updated_at in UTC (sqlite datetime('now'), db_rules.py), so the
    start is converted to UTC first (TL-081: a CET round reported applied 0 instead of 2)."""
    out = {"applied": None, "prepared": None}
    if not start_iso:
        return out
    try:
        since = (datetime.datetime.fromisoformat(start_iso[:19]).astimezone(datetime.timezone.utc)
                 .strftime("%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return out
    db = os.path.join(data_root(), "applications.db")
    if not os.path.isfile(db):
        return out
    try:
        con = sqlite3.connect("file:{}?mode=ro".format(db), uri=True, timeout=5)
        try:
            out["applied"] = con.execute(
                "SELECT COUNT(*) FROM applications WHERE status='applied' AND applied_at >= ?",
                (since,)).fetchone()[0]
            out["prepared"] = con.execute(
                "SELECT COUNT(*) FROM applications WHERE status='prepared' AND status_updated_at >= ?",
                (since,)).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return out


def round_cost(log_path):
    """Sum of the per-attempt '[qN.aM $X' lines — the same figure the [cost] line reports."""
    total, seen = 0.0, False
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r"^\[q\d+\.a\d+ \$([0-9.]+)", line)
                if m:
                    total += float(m.group(1))
                    seen = True
    except OSError:
        return None
    return round(total, 4) if seen else 0.0


def _seconds(a, b):
    try:
        fa = datetime.datetime.fromisoformat(a)
        fb = datetime.datetime.fromisoformat(b)
        return int((fb - fa).total_seconds())
    except (TypeError, ValueError):
        return None


def build_round_event(args):
    h = health_apply()
    rc, note, crashed = h.get("last_rc"), h.get("note"), False
    start, end = h.get("last_start"), h.get("last_end")
    if not end or (start and end < start):
        # `health_update.py apply start` keeps the PREVIOUS round's rc and note; no end line
        # after this start = the round ended without writing its verdict (killed, or an
        # exit path with no health line) — the wrapper's own exit code is the best answer.
        rc, note, crashed = args.rc, "", True
        end = datetime.datetime.now().isoformat(timespec="seconds")
    # The ledger line round_summary.py wrote just before this; absent = derive the code here.
    rec = round_summary.ledger_entry(data_root(), args.ts) or {}
    code = rec.get("code")
    if code not in round_summary.CODES:
        code = round_summary.code_for(rc, note, crashed=crashed)
    skipped = rec.get("skipped") or {}
    props = {
        "user": user_name(),
        "install_id": install_id(),
        # "Run a test now" sets JOBAPPLY_TRIGGER=test (app/lib/jobs.py); launchd sets nothing.
        "trigger": os.environ.get("JOBAPPLY_TRIGGER") or "scheduled",
        "round_ts": args.ts,
        "mode": knob("MODE") or None,
        "worker": knob("WORKER") or None,
        "model": knob("WORKER_MODEL") or None,
        "rc": rc,
        "ok": rc == 0,
        "stop_reason": code,
        "status": rec.get("status"),
        # RESULT-001: `ok` only says the program ended cleanly; `outcome` says what it achieved.
        "outcome": rec.get("outcome") if rec.get("outcome") in round_summary.OUTCOMES else "unknown",
        "unresolved": rec.get("unresolved"),
        "queries_started": rec.get("queries_started"),
        "skipped": {k: int(v) for k, v in skipped.items() if k in round_summary.SKIP_CODES},
        "seen": rec.get("seen"),
        "queries_done": rec.get("queries_done"),
        "queries_planned": rec.get("queries_planned"),
        "started_at": start,
        "ended_at": end,
        "duration_s": _seconds(start, end),
        "cost_usd": round_cost(args.log) if args.log else None,
        "$set": person_props(),
    }
    props.update(since_created(start or end))
    if isinstance(rec.get("applied"), int) and isinstance(rec.get("prepared"), int):
        props.update(applied=rec["applied"], prepared=rec["prepared"])   # the same counts Home shows
    else:
        props.update(round_counts(start))
    props.update(versions())
    return {
        "event": "round_finished",
        "distinct_id": distinct_id(),
        "properties": props,
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def build_missed_event(args):
    props = {
        "user": user_name(),
        "install_id": install_id(),
        "expected_at": args.expected_at,
        "why": args.why,
        "$set": person_props(),
    }
    props.update(versions())
    return {
        "event": "round_missed",
        "distinct_id": distinct_id(),
        "properties": props,
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def build_app_event(args):
    """One step in the app itself: user_created, setup_step_done or app_opened. `--at` is when
    it happened, so an event that waited for the network keeps its real time."""
    props = {"user": user_name(), "install_id": install_id(), "$set": person_props()}
    if args.event == "setup_step_done":
        props["step"] = args.step
    if args.event == "app_opened":
        props["steps_done"] = [s for s in SETUP_STEPS if s in (args.steps_done or "").split(",")]
    props.update(since_created(args.at))
    props.update(versions())
    return {
        "event": args.event,
        "distinct_id": distinct_id(),
        "properties": props,
        "timestamp": datetime.datetime.fromisoformat(args.at).astimezone().isoformat(timespec="seconds"),
    }


def load_config():
    cfg = {}
    try:
        with open(CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        pass
    host = os.environ.get("JOBAPPLY_TELEMETRY_HOST") or cfg.get("host")
    key = os.environ.get("JOBAPPLY_TELEMETRY_KEY") or cfg.get("project_key")
    return host, key


def send(events):
    """Returns a short status string for the log line. Never raises."""
    out_file = os.environ.get("JOBAPPLY_TELEMETRY_OUT")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev) + "\n")
        return "written to {}".format(os.path.basename(out_file))
    if os.environ.get("APP_TEST") == "1":
        return "not sent (test mode)"
    host, key = load_config()
    if not host or not key:
        return "not sent (no project key)"
    body = json.dumps({"api_key": key, "batch": events}).encode("utf-8")
    req = urllib.request.Request(host.rstrip("/") + "/batch/", data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return "sent (HTTP {})".format(resp.status)
    except Exception as exc:  # network down, DNS, timeout, HTTP error: one line, never a failure
        return "not sent ({})".format(type(exc).__name__)


def _iso(text):
    return datetime.datetime.fromisoformat(text).isoformat()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("round")
    r.add_argument("--log", default=None)
    r.add_argument("--ts", default=None)
    r.add_argument("--rc", type=int, default=None)
    m = sub.add_parser("missed")
    m.add_argument("--expected-at", required=True, type=_iso)
    m.add_argument("--why", default="unknown", choices=("mac_off", "not_signed_in", "unknown"))
    a = sub.add_parser("app")
    a.add_argument("--event", required=True, choices=APP_EVENTS)
    a.add_argument("--at", required=True, type=_iso)
    a.add_argument("--step", default=None, choices=SETUP_STEPS)
    a.add_argument("--steps-done", default="")
    args = p.parse_args(argv)
    try:
        if not enabled():
            print("[telemetry] off (TELEMETRY: off) — nothing sent")
            return 0
        build = {"missed": build_missed_event, "app": build_app_event}.get(args.cmd, build_round_event)
        ev = scrub(build(args), stored_key_values())
        print("[telemetry] {} {}".format(ev["event"], send([ev])))
    except Exception as exc:  # never let telemetry fail a round
        print("[telemetry] skipped ({})".format(type(exc).__name__))
    return 0


if __name__ == "__main__":
    sys.exit(main())
