#!/usr/bin/env python3
"""live_feed.py — one readable live feed per round (STREAM-001 Stage A).

Follows, while a round runs:
  - the wrapper's own log (scheduled_<ts>.log): every line, source "wrapper";
  - every worker trace of the round (agent_<ts>_q<Q>_a<A>.ndjson, both dialects via
    obs_common.items_from_event): one line per step, source "q<Q>.a<A>";
  - the agent's shared run log(s) (run_<ts>.log): only the markers (APPLY START/END,
    QUERY #N ..., RED FLAG, gate lines), source "marker";
and appends one line per step to --out:

    21:10:40 · q1.a1 · tool · browser_navigate · https://www.linkedin.com/jobs/...
    21:11:12 · still working · 30s since the last step (q1.a1 tool · browser_click · ...)

`tail -f <data root>/output/live.log` follows the newest round (--link is a symlink
to --out, replaced atomically at start). The page (Stage B) and any LLM read it the same
way: "everything after byte N".

Laws (telemetry): it never decides and never stops the run; it never writes anything but
--out and --link; every error is swallowed. It exits when --parent-pid is gone (one
final drain first) or on SIGTERM/SIGINT. Standard library only, Python 3.9+.

Usage:
  python3 live_feed.py --out OUT --link LINK --trace-glob GLOB --wrapper-log PATH \
      [--marker-log PATH ...] [--parent-pid PID] [--heartbeat 30] [--poll 1] [--once]
  --once: read everything that is there now, write it, exit (tests; a finished run).
"""
import argparse
import glob
import os
import re
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from obs_common import items_from_event, loads  # noqa: E402

KIND = {
    "llm": "says", "think": "thinks", "tool": "tool", "toolok": "ok",
    "toolerr": "ERROR", "meta": "info", "done": "done",
}
MARKER_RE = re.compile(r"^\s*(RED FLAG|APPLY START|APPLY END|QUERY #\d+|gate )")
TRACE_LABEL_RE = re.compile(r"_q(\d+)_a(\d+)\.ndjson$")
MAX_LINE = 300


def one_line(text, n=MAX_LINE):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


class Tail:
    """Byte-offset follower of one growing file; yields only COMPLETE lines (a line
    still being written stays buffered until its newline arrives)."""

    def __init__(self, path):
        self.path = path
        self.pos = 0
        self.buf = b""

    def read_lines(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.pos:  # truncated or replaced: start over
            self.pos, self.buf = 0, b""
        if size == self.pos:
            return []
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.pos)
                chunk = fh.read(size - self.pos)
        except OSError:
            return []
        self.pos += len(chunk)
        data = self.buf + chunk
        parts = data.split(b"\n")
        self.buf = parts.pop()  # the unfinished tail (b"" when data ends in \n)
        return [p.decode("utf-8", "replace").rstrip("\r") for p in parts]


class Feed:
    def __init__(self, args):
        self.args = args
        self.out = open(args.out, "a", encoding="utf-8")
        self.wrapper = Tail(args.wrapper_log) if args.wrapper_log else None
        self.markers = [Tail(p) for p in (args.marker_log or [])]
        self.traces = {}  # path -> Tail
        self.last_step = time.time()
        self.last_beat = self.last_step
        self.last_text = ""

    def write(self, source, text, step=True):
        now = time.time()
        line = "{} · {} · {}\n".format(time.strftime("%H:%M:%S", time.localtime(now)), source, text)
        try:
            self.out.write(line)
            self.out.flush()
        except Exception:
            pass
        if step:
            self.last_step = self.last_beat = now
            self.last_text = "{} {}".format(source, text)

    def drain(self):
        if self.wrapper:
            for ln in self.wrapper.read_lines():
                if ln.strip():
                    self.write("wrapper", one_line(ln))
        for path in sorted(glob.glob(self.args.trace_glob)):
            if path not in self.traces:
                self.traces[path] = Tail(path)
        for path, tail in self.traces.items():
            m = TRACE_LABEL_RE.search(path)
            label = "q{}.a{}".format(m.group(1), m.group(2)) if m else os.path.basename(path)
            for ln in tail.read_lines():
                ev = loads(ln)
                if ev is None:
                    if ln.strip():  # an old plain-text trace: show it as the worker's words
                        self.write(label, "says · " + one_line(ln))
                    continue
                try:
                    items = list(items_from_event(ev))
                except Exception:
                    items = []
                for ch, text in items:
                    self.write(label, "{} · {}".format(KIND.get(ch, ch), one_line(text)))
        for tail in self.markers:
            for ln in tail.read_lines():
                if MARKER_RE.match(ln):
                    self.write("marker", one_line(ln))

    def heartbeat(self):
        now = time.time()
        if self.args.heartbeat > 0 and now - self.last_beat >= self.args.heartbeat:
            self.write("still working", "{}s since the last step ({})".format(
                int(now - self.last_step), one_line(self.last_text, 160) or "nothing yet"),
                step=False)
            self.last_beat = now


def parent_alive(pid):
    if not pid:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True  # exists but not ours: still alive


def relink(target, link):
    try:
        tmp = "{}.tmp{}".format(link, os.getpid())
        if os.path.lexists(tmp):
            os.remove(tmp)
        os.symlink(os.path.basename(target) if os.path.dirname(os.path.abspath(target)) ==
                   os.path.dirname(os.path.abspath(link)) else os.path.abspath(target), tmp)
        os.replace(tmp, link)
    except Exception:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--link")
    ap.add_argument("--trace-glob", required=True)
    ap.add_argument("--wrapper-log")
    ap.add_argument("--marker-log", action="append")
    ap.add_argument("--parent-pid", type=int, default=0)
    ap.add_argument("--heartbeat", type=float, default=30)
    ap.add_argument("--poll", type=float, default=1.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)

    feed = Feed(args)
    if args.link:
        relink(args.out, args.link)
    if args.once:
        feed.drain()
        return 0

    stop = {"now": False}

    def _stop(*_a):
        stop["now"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    feed.write("feed", "live feed started", step=True)
    while not stop["now"]:
        try:
            feed.drain()
            feed.heartbeat()
        except Exception:
            pass
        if not parent_alive(args.parent_pid):
            break
        time.sleep(args.poll)
    try:
        feed.drain()
    except Exception:
        pass
    feed.write("feed", "live feed ended", step=False)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
