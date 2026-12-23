"""app/lib/usage_reports.py — MONITOR-001 phase C, small version (owner, 2026-12-23):
who created a user, how far the setup got, and who still opens the app.

Three events, sent by claude_applicator/telemetry.py (`app` command; it owns the switch,
the scrubbing and the network):
  user_created      once, with the creation time from user.json — also for a user made before
                    this existed
  setup_step_done   once per setup step (setup_page.STEPS), at the moment it is first seen done
  app_opened        at most once a day, with the steps done so far

note() is called at start-up and after each page request; the work runs in one background
thread, so no page waits for it. What was reported lives in app_state["usage_reports"]:
{created, opened, steps, pending}. A report that could not be sent stays in `pending` with its
real time and goes out later. While the switch is off nothing is queued, and what happens then
is never reported afterwards. Only for a logged-in user; every failure is swallowed."""
import datetime
import os
import subprocess
import sys
import threading
import time

from . import actions, paths, setup_page, state, telemetry_notice, users

TELEMETRY_PY = os.path.join(paths.ENGINE_DIR, "telemetry.py")
STATE_KEY = "usage_reports"
MAX_PENDING = 30
RETRY_S = 600        # after a failed send
TIMEOUT_S = 25       # telemetry.py's own network limit is 8 s

_lock = threading.Lock()
_again = threading.Event()
_quiet_day = None    # nothing left to report on this day: note() returns at once
_next_send = 0.0


def _now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def active():
    if not users.active_user() or users.login_mode():
        return False
    # A test server must not leave threads behind; a test that wants reports names a file.
    return not actions.test_mode() or bool(os.environ.get("JOBAPPLY_TELEMETRY_OUT"))


def note():
    """Something happened in the app. Cheap; never raises, never blocks."""
    try:
        if not active() or _quiet_day == datetime.date.today().isoformat():
            return
        _again.set()
        if not _lock.acquire(blocking=False):
            return   # the running thread looks once more before it ends
        try:
            threading.Thread(target=_run, name="usage-reports", daemon=True).start()
        except Exception:
            _lock.release()
    except Exception:
        pass


def _run():
    try:
        while _again.is_set():
            _again.clear()
            check()
    except Exception:
        pass
    finally:
        _lock.release()


def check():
    """One pass: what is new since the last one is queued, then the queue is sent."""
    global _quiet_day
    today = datetime.date.today().isoformat()
    saved = state.load_state().get(STATE_KEY)
    first = not isinstance(saved, dict)
    rec = dict(saved) if not first else {}
    done_map = setup_page.done_steps()
    done = [key for key in setup_page.STEP_KEYS if done_map[key]]
    known = [key for key in rec.get("steps") or [] if key in setup_page.STEP_KEYS]
    pending = list(rec.get("pending") or [])
    if telemetry_notice.enabled():
        if not rec.get("created"):
            pending.append({"event": "user_created", "at": _created() or _now()})
        # The first pass for a user who is already set up: when each step was done is
        # unknown, so none is reported; app_opened carries the list.
        if not first:
            pending += [{"event": "setup_step_done", "at": _now(), "step": key}
                        for key in done if key not in known]
        if rec.get("opened") != today:
            pending.append({"event": "app_opened", "at": _now(), "steps_done": ",".join(done)})
    else:
        pending = []
    new = {"created": True, "opened": today,
           "steps": [key for key in setup_page.STEP_KEYS if key in done or key in known],
           "pending": pending[-MAX_PENDING:]}
    if new != saved:
        state.update_state(**{STATE_KEY: new})
    if new["pending"]:
        new["pending"] = _send(new["pending"])
        state.update_state(**{STATE_KEY: new})
    if not new["pending"] and len(new["steps"]) == len(setup_page.STEP_KEYS):
        _quiet_day = today


def _created():
    created = (users.load(users.active_user()) or {}).get("created")
    try:
        return datetime.datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _send(pending):
    """Sends in order; returns what is left (everything from the first failure on)."""
    global _next_send
    if time.monotonic() < _next_send:
        return pending
    for i, item in enumerate(pending):
        argv = [sys.executable, TELEMETRY_PY, "app", "--event", item["event"], "--at", item["at"]]
        if item.get("step"):
            argv += ["--step", item["step"]]
        if item.get("steps_done"):
            argv += ["--steps-done", item["steps_done"]]
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        # "sent (HTTP 200)" and a test's "written to <file>" are done; "off" too: nothing may go.
        if not (" sent (HTTP 2" in out or " written to " in out or "] off " in out):
            _next_send = time.monotonic() + RETRY_S
            return pending[i:]
    return []
