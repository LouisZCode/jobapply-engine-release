"""app/lib/rounds.py — the Home page's "Last run" card (ANY-USER-001 C5 + C7).

The engine owns the rounds ledger (<data root>/output/rounds.jsonl). This module asks
claude_applicator/round_summary.py for `last` (which also sees a run that was killed
before it could write its line) and `missed`, the way daily.py asks query_plan.py:
bounded and fail-soft. It only turns the answer into words."""
import datetime
import json
import os
import subprocess
import sys

from . import actions, paths, words

ROUND_SUMMARY_PY = os.path.join(paths.ENGINE_DIR, "round_summary.py")
TIMEOUT_S = 5
MAX_GROUPS = 5


def _ask(command):
    """One `round_summary.py <command>` answer as a dict, or None when it failed."""
    argv = [sys.executable, ROUND_SUMMARY_PY, command,
            "--data", paths.DATA_ROOT or paths.ENGINE_DIR]
    if command == "missed" and actions.test_mode():
        # Never look at this Mac's real schedule from a test server.
        argv += ["--plist", os.environ.get("APP_TEST_SCHEDULE_PLIST", os.devnull)]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=True)
        data = json.loads(done.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    return data if isinstance(data, dict) else None


def _moment(text):
    try:
        return datetime.datetime.fromisoformat(text).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _groups(skipped):
    """([{"count", "text"}] largest first, at most 5; the number of jobs left over)."""
    totals = {}
    if isinstance(skipped, dict):
        for code, n in skipped.items():
            code = code if code in words.CODES else "other"
            if _count(n):
                totals[code] = totals.get(code, 0) + n
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    groups = [{"count": n, "text": words.count_phrase(code)} for code, n in ranked[:MAX_GROUPS]]
    return groups, sum(n for _code, n in ranked[MAX_GROUPS:])


def _foot(record):
    parts = []
    start, end = _moment(record.get("started_at")), _moment(record.get("ended_at"))
    if start and end and end >= start:
        minutes = int((end - start).total_seconds() // 60)
        parts.append("Took {} min".format(minutes) if minutes else "Took under a minute")
    cost = record.get("cost_usd")
    if isinstance(cost, (int, float)) and cost > 0:
        parts.append("AI cost about ${:.2f}".format(cost) if cost >= 0.01 else "AI cost under $0.01")
    return " · ".join(parts)


def _view(headline, tone="plain", detail="", **more):
    view = {"headline": headline, "tone": tone, "detail": detail, "when": "", "groups": [],
            "more": 0, "foot": "", "signed_out": False, "run_now": False}
    view.update(more)
    return view


def _result(record, applied, prepared, seen):
    """RESULT-001: (headline, tone, detail) from the round's `outcome`, or None for an older
    record without one and for the outcomes whose wording below already fits."""
    outcome, code = record.get("outcome"), record.get("code")
    planned, done = _count(record.get("queries_planned")), _count(record.get("queries_done"))
    acted = " and ".join(t for t in ("{} sent".format(applied) if applied else "",
                                     "{} prepared".format(prepared) if prepared else "") if t)
    if outcome == "needs_review":
        n = _count(record.get("unresolved")) or 1
        return ("{} not confirmed".format(words.plural(n, "submission")), "warn",
                ("{}. ".format(acted) if acted else "")
                + "Check with the company before you apply there again.")
    if outcome == "stopped":
        return "You stopped the run", "plain", (acted + ".") if acted else "Nothing was sent."
    if outcome == "blocked" and code == "daily_cap":
        return "No search started. Today's limit is full.", "warn", ""
    if outcome == "blocked" and code in ("ok", "no_match"):
        return "No search started", "warn", "The reason was not recorded."
    if outcome == "partial" and planned > done:
        left = words.plural(planned - done, "search", "searches") + " unfinished"
        why = words.RUN.get(code, "") if code not in ("ok", "no_match") else ""
        return "{}. {}.".format(acted, left) if acted else left[0].upper() + left[1:] + ".", "warn", why
    if outcome == "no_match" and planned:
        return ("Checked {}. No matches this time.".format(words.plural(planned, "search", "searches")),
                "plain", "Looked at {}.".format(words.plural(seen, "job")) if seen else "")
    return None


def _from_record(record):
    status, code = record.get("status"), record.get("code")
    applied, prepared = _count(record.get("applied")), _count(record.get("prepared"))
    seen = _count(record.get("seen"))
    detail = words.RUN.get(code, words.RUN["error"]) if isinstance(code, str) else ""
    run_now = False
    if status == "applied" or (applied and status != "signed_out"):
        headline, tone = "Sent " + words.plural(applied, "application"), "ok"
        if prepared:
            headline += " and prepared {}".format(prepared)
    elif status == "prepared":
        headline, tone = "Prepared " + words.plural(prepared, "application"), "ok"
    elif status == "signed_out":
        headline, tone, detail = "You are signed out of LinkedIn", "bad", words.RUN["signed_out"]
    elif status == "nothing_found":
        tone = "plain"
        if code == "daily_cap":
            headline, tone = "Did not apply: today's limit was reached", "warn"
            detail = ""
        elif code == "no_searches":
            headline, tone = "Did not run: no job search is on", "warn"
        elif seen:
            headline = "Looked at {}, none fit".format(words.plural(seen, "job"))
        else:
            headline = "No new jobs to look at"
    elif status == "stopped":
        headline, tone, run_now = "The run stopped early", "warn", True
    elif status == "skipped" or (status == "failed" and not seen):
        headline, tone, run_now = "The run did not happen", "bad", True
    else:
        headline, tone, run_now = "The run did not finish", "bad", True
    result = _result(record, applied, prepared, seen) if status != "signed_out" else None
    if result:
        headline, tone, detail = result
        run_now = run_now and record.get("outcome") not in ("needs_review", "stopped")
    groups, more = _groups(record.get("skipped"))
    ended = _moment(record.get("ended_at")) or _moment(record.get("started_at"))
    shown_when = words.when(ended)
    if record.get("kind") == "test" and shown_when:
        shown_when += " · test run"
    return _view(headline, tone, detail, when=shown_when, groups=groups, more=more,
                 foot=_foot(record), signed_out=status == "signed_out", run_now=run_now)


def _from_missed(missed):
    at = _moment(missed.get("expected_at"))
    why = {"mac_off": "The Mac was off or restarting at that time.",
           "not_signed_in": "Nobody was signed in to the Mac at that time."}.get(
               missed.get("why_code"), "We do not know why.")
    return _view("The scheduled run didn't start", "bad", why, when=words.when(at), run_now=True)


def _first_run(schedule_installed, run_time, busy, now=None):
    if busy:
        return _view("A run is working now")
    if not schedule_installed:
        return _view("No run yet", detail="Press Run now below, or turn on the daily run "
                                          "under Schedule.", run_now=True)
    now = now or datetime.datetime.now()
    day = "today" if run_time > now.strftime("%H:%M") else "tomorrow"
    return _view("No run yet", detail="Your first run is {} at {}.".format(day, run_time))


def card(schedule_installed, run_time, busy):
    """The view model of the "Last run" card. Always one headline."""
    last, missed = _ask("last"), _ask("missed")
    if missed and missed.get("missed") is True and not busy:
        return _from_missed(missed)
    if last is None:
        return _view("We could not read the last run")
    if not last:
        return _first_run(schedule_installed, run_time, busy)
    return _from_record(last)
