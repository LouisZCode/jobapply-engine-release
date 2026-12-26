"""app/lib/live.py — read the engine's live feed, "everything after byte N"
(STREAM-001 Stage B1, app side of claude_applicator/live_feed.py — read only).

Every engine round appends one line per step to
<DATA_ROOT>/output/live_<YYYYMMDD_HHMMSS>.log and keeps the symlink
<DATA_ROOT>/output/live.log pointing at the newest one. Line format:

    21:10:40 · q1.a1 · tool · browser_navigate · https://www.linkedin.com/jobs/...
    21:11:12 · still working · 30s since the last step (q1.a1 tool · browser_click ...)

(the separator is " · ", a spaced U+00B7; worker sources q<Q>.a<A> carry a kind as
the next field: says/thinks/tool/ok/ERROR/info/done). The last line of a finished
round is "<HH:MM:SS> · feed · live feed ended", and while a round runs
<DATA_ROOT>/output/.apply.lock/pid holds the wrapper's pid. The data root follows
actions.health_snapshot's convention: paths.DATA_ROOT or paths.ENGINE_DIR.

read() answers ONE question for the Home page's poller — "give me the complete
lines after byte N" — cheaply, and never raises (the page polls it every 2 s).
"""
import os
import re

from lib import paths

RUN_RE = re.compile(r"live_(\d{8}_\d{6})\.log$")
ENDED_RE = re.compile(r"^\d{2}:\d{2}:\d{2} · feed · live feed ended$")
LOCK_PID_FILE = os.path.join("output", ".apply.lock", "pid")
DEFAULT_MAX_BYTES = 65536
TAIL_BYTES = 64 * 1024  # a fresh view reads at most this much
TAIL_LINES = 200  # and keeps only the last 200 complete lines


def read(after=None, run=None, max_bytes=DEFAULT_MAX_BYTES):
    """The feed's state + the complete lines after byte `after`. Never raises; every
    key below is always present (lines [] and next 0 when the feed doesn't exist).

    {"exists": bool, "run": "YYYYMMDD_HHMMSS" or None,
     "started": "YYYY-MM-DD HH:MM" or "",
     "running": bool,        # lock pid alive AND no "live feed ended" last line
     "reset": bool,          # the page must drop what it has (fresh view / new run)
     "next": int,            # byte offset to ask for next time
     "lines": [str]}
    """
    try:
        return _read_feed(_int_or_none(after), run, _int_or_none(max_bytes))
    except Exception:
        return _missing()


def _missing():
    return {
        "exists": False,
        "run": None,
        "started": "",
        "running": False,
        "reset": False,
        "next": 0,
        "lines": [],
    }


def _int_or_none(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _feed_path():
    return os.path.join(paths.DATA_ROOT or paths.ENGINE_DIR, "output", "live.log")


def _run_of(path):
    """The round timestamp from the symlink target's basename, None if it isn't a
    symlink or doesn't name a live_<ts>.log (a plain live.log has no run id)."""
    try:
        target = os.readlink(path)
    except OSError:
        return None
    m = RUN_RE.search(os.path.basename(target))
    return m.group(1) if m else None


def _started_of(ts):
    """'YYYYMMDD_HHMMSS' -> 'YYYY-MM-DD HH:MM' (what the page shows)."""
    if not ts or len(ts) != 15 or ts[8] != "_":
        return ""
    return "{}-{}-{} {}:{}".format(ts[0:4], ts[4:6], ts[6:8], ts[9:11], ts[11:13])


def _tail_offset(path, size):
    """Byte offset where a fresh view starts: the first complete line of the last
    TAIL_BYTES (a window that begins mid-line starts after its first "\n")."""
    window = min(TAIL_BYTES, size)
    with open(path, "rb") as fh:
        fh.seek(size - window)
        chunk = fh.read(window)
    nl = chunk.find(b"\n")
    if nl == -1:
        # No newline in the window: no complete line in it (or the file is one
        # unterminated line) — nothing to show from the tail.
        return size
    if window == size:
        return 0  # the whole file is in the window: nothing is partial
    return size - window + nl + 1


def _complete_lines(path, start, size, max_bytes):
    """At most max_bytes from `start`, whole lines only. Returns (lines, next): next
    is the offset just past the last returned line, `start` when none was complete."""
    want = min(size - start, max_bytes)
    if want <= 0:
        return [], start
    with open(path, "rb") as fh:
        fh.seek(start)
        chunk = fh.read(want)
    cut = chunk.rfind(b"\n")
    if cut == -1:
        return [], start  # nothing complete arrived yet
    data = chunk[: cut + 1]
    lines = [
        raw.decode("utf-8", "replace").rstrip("\r")
        for raw in data.split(b"\n")[:-1]  # data ends in "\n": drop the empty tail
    ]
    return lines, start + cut + 1


def _lock_pid(root):
    try:
        with open(os.path.join(root, LOCK_PID_FILE), encoding="utf-8") as fh:
            return int((fh.read() or "").strip())
    except (OSError, ValueError):
        return None


def round_busy():
    """The scheduled wrapper can own the lock even before a feed exists."""
    root = paths.DATA_ROOT or paths.ENGINE_DIR
    pid = _lock_pid(root)
    if pid is None or pid <= 0:
        return os.path.isdir(os.path.dirname(os.path.join(root, LOCK_PID_FILE)))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


def _lock_line(name):
    path = os.path.join(paths.DATA_ROOT or paths.ENGINE_DIR, "output", ".apply.lock", name)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline().strip()
    except (OSError, UnicodeError):
        return ""


def control():
    """STOP-001: {"run": id, "stopping": bool} of the run that is working now, whoever
    started it. "" = nothing to stop. It lives in the run's own lock, so it survives an app
    restart and can never point at another user's or a later run."""
    run = _lock_line("run") if round_busy() else ""
    return {"run": run, "stopping": bool(run) and _lock_line("stop") == run}


def request_stop(run):
    """Ask exactly this run to stop. The run does it itself (worker_lib.sh): no further
    Submit starts, one that was already pressed may still be confirmed. False = that run is
    not working any more."""
    now = control()
    if not run or now["run"] != run:
        return False
    if now["stopping"]:
        return True
    lock = os.path.join(paths.DATA_ROOT or paths.ENGINE_DIR, "output", ".apply.lock")
    tmp = os.path.join(lock, "stop.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(run + "\n")
        os.replace(tmp, os.path.join(lock, "stop"))
    except OSError:          # the run ended this moment and took its lock with it
        return False
    return True


def lock_group():
    """The process group of the working run, or None."""
    pid = _lock_pid(paths.DATA_ROOT or paths.ENGINE_DIR)
    try:
        return os.getpgid(pid) if pid and pid > 0 else None
    except OSError:
        return None


def _last_line_is_end(path, size):
    """True when the file's last line is the feed's own 'live feed ended' sign-off."""
    window = min(4096, size)
    with open(path, "rb") as fh:
        fh.seek(size - window)
        chunk = fh.read(window)
    if chunk.endswith(b"\n"):
        chunk = chunk[:-1]
    last = chunk.rsplit(b"\n", 1)[-1].decode("utf-8", "replace").strip()
    return bool(ENDED_RE.match(last))


def _is_running(root, path, size):
    """A round is running when the wrapper's lock pid is alive AND the feed hasn't
    written its end line (the feed process can outlive a killed wrapper briefly)."""
    if _last_line_is_end(path, size):
        return False
    pid = _lock_pid(root)
    if pid is None:
        return False
    try:
        os.kill(pid, 0)  # signal 0: existence check only
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but not ours: still alive
    except OSError:
        return False


def _read_feed(after, run, max_bytes):
    path = _feed_path()
    try:
        size = os.path.getsize(path)
    except OSError:
        return _missing()

    ts = _run_of(path)
    reset = after is None or after < 0 or (run is not None and run != ts) or after > size
    if reset:
        # Fresh view: the last TAIL_LINES complete lines of the last TAIL_BYTES.
        start = _tail_offset(path, size)
        lines, next_offset = _complete_lines(path, start, size, max_bytes)
        lines = lines[-TAIL_LINES:]
    else:
        lines, next_offset = _complete_lines(path, after, size, max_bytes)

    return {
        "exists": True,
        "run": ts,
        "started": _started_of(ts),
        "running": _is_running(os.path.dirname(os.path.dirname(path)), path, size),
        "reset": reset,
        "next": next_offset,
        "lines": lines,
    }
