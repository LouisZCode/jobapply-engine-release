#!/usr/bin/env python3
"""app/tools/show_log.py — LOG-001 (owner, 2026-12-11): read the per-user APP USAGE LOG.

One readable line per event from <data root>/logs/app-YYYY-MM-DD.ndjson (and its
logs/archive/*.gz for older days), newest last:

    16:41:04 ERROR  CV editor      job cv_import failed — Something went wrong. [no_output]
    16:41:05 ERROR  CV editor      crash ValueError on POST /profile/cv/save
      <full traceback, indented>

READ-ONLY: this tool never writes, never touches keys, the database or a profile —
it reads the log files and prints.

Usage:
    python3 app/tools/show_log.py --user luis              # ~/JobApply/users/luis/data
    python3 app/tools/show_log.py --data /path/to/data     # any data root
    --errors          only warn + error lines (the "what broke" view)
    --days N          today + the N-1 days before it (default 1)
    --tail N          only the last N events (after filtering)
"""
import argparse
import datetime
import gzip
import json
import os
import sys

USERS_ROOT = (os.environ.get("JOBAPPLY_USERS_DIR")
              or os.path.join(os.path.expanduser("~"), "JobApply", "users"))

_BASE_FIELDS = ("ts", "kind", "level", "user", "app_run", "page")


def day_files(log_dir, archive_dir, days):
    """One file per requested day — the plain daily file, or its archive .gz when
    the plain one has already been rotated away."""
    for day in days:
        plain = os.path.join(log_dir, "app-{}.ndjson".format(day))
        if os.path.exists(plain):
            yield plain, open
            continue
        zipped = os.path.join(archive_dir, "app-{}.ndjson.gz".format(day))
        if os.path.exists(zipped):
            yield zipped, gzip.open


def read_events(data_dir, days):
    """The requested days' events, oldest first. Broken/legacy lines are skipped
    silently (a log reader must never make noise about the log)."""
    log_dir = os.path.join(data_dir, "logs")
    archive_dir = os.path.join(log_dir, "archive")
    events = []
    for path, opener in day_files(log_dir, archive_dir, days):
        try:
            with opener(path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        except (OSError, EOFError):
            continue
    events.sort(key=lambda ev: ev.get("ts") or "")
    return events


def describe(event):
    """The readable middle of the line — per kind, the story words."""
    kind = event.get("kind") or "?"
    if kind == "request":
        text = "{} {} → {}".format(event.get("method") or "?",
                                   event.get("path") or "?",
                                   event.get("status") or "?")
        if event.get("to"):
            text += " to {}".format(event["to"])
        if event.get("ms") is not None:
            text += " ({} ms)".format(event["ms"])
        return text
    if kind == "job":
        return "job {} {}".format(event.get("name") or "?", event.get("event") or "?")
    if kind == "crash":
        return "crash {} on {} {}".format(event.get("exc") or "?",
                                          event.get("method") or "?",
                                          event.get("path") or "?")
    if kind == "action":
        ok = event.get("ok")
        return "action {} {}".format(event.get("name") or "?",
                                     "ok" if ok else "FAILED" if ok is False else "?")
    return kind


# Fields the AI-speed line consumes — hidden from the key=value extras when the
# speed line rendered (tokens_in stays visible there: the speed line shows the
# OUTPUT tokens, the rate and the model).
_JOB_SPEED_KEYS = ("seconds", "tokens_out", "tok_per_s", "model")


def _job_speed(event):
    """Owner P1 (2026-12-12), AI speed: a successful AI text job's finish as ONE
    readable line — `job cv_change done in 26.0 s · 2,878 tokens · 110 tok/s
    (glm-5.3-flash)`. Failures (ok False) keep the plain event words + the
    reason/message form; events without tokens or seconds keep the plain form too."""
    if event.get("ok") is False:
        return None
    seconds = event.get("seconds")
    tokens_out = event.get("tokens_out")
    if not seconds or tokens_out is None:
        return None
    model = str(event.get("model") or "")
    if "/" in model:
        model = model.partition("/")[2] or model
    return "job {} done in {} s · {} tokens · {} tok/s ({})".format(
        event.get("name") or "?", seconds, "{:,}".format(int(tokens_out)),
        event.get("tok_per_s") or "?", model or "the AI")


def extras(event, skip=()):
    """Leftover fields as key=value (message/reason/traceback handled separately)."""
    parts = []
    for key in sorted(event):
        if key in _BASE_FIELDS or key in ("message", "reason", "traceback",
                                          "method", "path", "status", "to", "ms",
                                          "name", "event", "ok", "exc") or key in skip:
            continue
        parts.append("{}={}".format(key, event[key]))
    return " ".join(parts)


def print_event(event, today, out):
    """One readable line per event; a crash's traceback indented below its line."""
    ts = event.get("ts") or ""
    time_part = ts
    day = ts.split(" ")[0] if " " in ts else ""
    if " " in ts:
        time_part = ts.split(" ", 1)[1]
        if day != today:
            time_part = day[5:] + " " + time_part  # MM-DD HH:MM:SS for older days
    level = (event.get("level") or "info").upper()
    page = event.get("page") or "-"
    speed = _job_speed(event) if event.get("kind") == "job" else None
    text = speed or describe(event)
    line = "{:<13} {:<5} {:<14} {}".format(time_part, level, page, text)
    message = event.get("message")
    reason = event.get("reason")
    if message:
        line += " — {}".format(message)
    if reason:
        line += " [{}]".format(reason)
    extra = extras(event, _JOB_SPEED_KEYS if speed else ())
    if extra:
        line += "  ({})".format(extra)
    out.write(line + "\n")
    trace = event.get("traceback")
    if trace:
        for trace_line in str(trace).rstrip().splitlines():
            out.write("    " + trace_line + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read the per-user app usage log (read-only).")
    who = parser.add_mutually_exclusive_group()
    who.add_argument("--user", help="user name — reads ~/JobApply/users/<user>/data")
    who.add_argument("--data", help="a data root directory (uses its logs/ folder)")
    parser.add_argument("--errors", action="store_true",
                        help="only warn and error events")
    parser.add_argument("--days", type=int, default=1,
                        help="today + the N-1 days before it (default 1)")
    parser.add_argument("--tail", type=int, default=0,
                        help="only the last N events (default: all)")
    args = parser.parse_args(argv)

    if args.data:
        data_dir = args.data
    elif args.user:
        data_dir = os.path.join(USERS_ROOT, args.user, "data")
    else:
        parser.error("say whose log: --user NAME (or --data DIR)")
        return 2
    if not os.path.isdir(data_dir):
        sys.stderr.write("no data root at {}\n".format(data_dir))
        return 1

    today = datetime.date.today()
    days = [(today - datetime.timedelta(days=i)).isoformat()
            for i in range(max(1, args.days))]
    events = read_events(data_dir, days)
    if args.errors:
        events = [ev for ev in events if (ev.get("level") or "info") in ("warn", "error")]
    if args.tail and args.tail > 0:
        events = events[-args.tail:]

    out = sys.stdout
    if not events:
        out.write("no log events in the last {} day(s) under {}\n".format(
            max(1, args.days), os.path.join(data_dir, "logs")))
        return 0
    for event in events:
        print_event(event, today.isoformat(), out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
