"""app/lib/telemetry_notice.py — the plain list of what the usage statistics hold, and
the on/off switch (ANY-USER-001 C6).

The text lives here because docs/cm is not shipped. claude_applicator/telemetry.py is
what really sends: every property it builds must appear in SECTIONS below
(app/tests/test_telemetry_switch.py builds its events and compares the names).
"""
import re

from . import actions, paths

# (heading, [(the property names telemetry.py uses, the plain sentence), ...])
SECTIONS = (
    ("Who it is from", (
        (("name", "email"), "Your full name and email address, as written in your profile."),
        (("user", "app_user"), "Your Job Apply user name."),
        (("install_id",), "A random number for this installation. It does not come from your Mac."),
    )),
    ("When you start using Job Apply", (
        (("user_created_at", "minutes_since_created"),
         "When your user was created, and how long after that each of these reports happened."),
        (("step", "steps_done"),
         "Which of the five setup steps you have finished. Never what you typed in them."),
        ((), "That you opened the app, at most once a day."),
    )),
    ("After each run, a test run included", (
        (("round_ts", "started_at", "ended_at", "duration_s"), "When it started and ended, and how long it took."),
        (("trigger",), "Whether it was the schedule, \u201cRun now\u201d or a test."),
        (("mode",), "Prepare or Live."),
        (("worker", "model"), "Which AI and which model you use."),
        (("ok", "rc", "status", "stop_reason", "outcome"), "How it ended: a status, a result number and a reason from a fixed list."),
        (("applied", "prepared", "unresolved", "seen", "skipped", "queries_done", "queries_started", "queries_planned"),
         "Counts only: applications sent, prepared or not confirmed, jobs looked at, jobs skipped for each fixed reason, searches."),
        (("cost_usd",), "The estimated AI cost of the run."),
    )),
    ("When a planned night run did not happen", (
        (("expected_at", "why"), "When it should have run, and why from a fixed list."),
    )),
    ("With every report", (
        (("app_version", "engine_release", "engine_commit"), "The version of Job Apply."),
    )),
)

NOT_SENT = (
    "Your CV, your answers, cover letters or anything typed into a form.",
    "Job titles, company names, job links or job descriptions.",
    "Your phone number, address or salary.",
    "Passwords, keys or logins.",
)

FOOTNOTE = ("The statistics service (PostHog, servers in the EU) also sees your internet "
            "address, as every website does.")


def property_names():
    return {name for _heading, rows in SECTIONS for names, _text in rows for name in names}


def enabled():
    """The same reading as telemetry.py: the first `TELEMETRY:` line, default on."""
    try:
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"^TELEMETRY:\s*([^#]*)", line)
                if m:
                    return m.group(1).strip().lower() not in ("off", "no", "false", "0")
    except OSError:
        pass
    return True


def set_enabled(on):
    """Writes the knob through the one run_config writer. True = it reads back as asked."""
    try:
        actions.set_run_config_keys({"TELEMETRY": "on" if on else "off"})
    except OSError:
        return False
    return enabled() == bool(on)
