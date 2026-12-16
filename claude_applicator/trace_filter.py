#!/usr/bin/env python3
"""trace_filter.py — keep only the pi events the readers use (STREAM-001 P1).

pi's `--mode json` stream is ~20x larger than what JobApply reads (TL-007: 95% of the bytes
were token deltas, the system prompt twice and the end-of-run replay). worker_lib.sh pipes a
pi round's stdout through this filter before it reaches the trace file:

    pi -p … --mode json | python3 trace_filter.py > output/agent_<ts>_q<Q>_a<A>.ndjson

KEPT (what the readers in obs_common.py, live_feed.py and trace_result.py use):
  session                 the header (once)
  message_end  user       the prompt (small)
  message_end  assistant  the finished message: text, thinking, tool calls, usage + cost,
                          stopReason / errorMessage
  tool_execution_start    which tool, with which arguments
  tool_execution_end      its result, isError, durationMs
  everything else that is not on the DROP list (retries, compaction, agent_settled, and any
  event type a future pi adds — unknown is kept, never silently lost)
DROPPED: message_update (token deltas), message_start, turn_start, turn_end, agent_start,
  agent_end (replays every message), tool_execution_update, message_end of role system
  (the system prompt) and toolResult (the same result as tool_execution_end).
TRIMMED: every string longer than CAP characters (a page snapshot, a written file) is cut
  and marked; images become {"type": "image", "omitted": true}; opaque provider signatures
  (thinkingSignature, textSignature, thoughtSignature) are removed; a tool result keeps
  `content` and drops `details` / `structuredContent` (duplicates of the same output).
ADDED: "seen_at" — local ISO time the filter saw the event. pi's tool events carry no time;
  this one says WHEN each step happened.

Contract (pi docs json.md): read stdin continuously until EOF, split records on LF only
(bytes iteration), never stop reading — a reader that stops can stall pi. A line that is not
JSON, or that fails to process, is written through unchanged. A failing stdout (disk full)
never stops the draining. Always exit 0; the wrapper takes pi's exit code from PIPESTATUS.
Standard library only, Python 3.9+. JOBAPPLY_TRACE_FILTER=0 in worker_lib.sh skips it.
"""
import json
import sys
from datetime import datetime

CAP = 4000
DROP_TYPES = {
    "message_update", "message_start", "turn_start", "turn_end", "agent_start",
    "agent_end", "tool_execution_update",
}
DROP_ROLES = {"system", "toolResult"}
SIGNATURES = {"thinkingSignature", "textSignature", "thoughtSignature"}


def _trim(value):
    """Copy of value with long strings cut, images omitted, signatures removed."""
    if isinstance(value, str):
        if len(value) > CAP:
            return value[:CAP] + "…[cut {} chars]".format(len(value) - CAP)
        return value
    if isinstance(value, list):
        return [_trim(v) for v in value]
    if isinstance(value, dict):
        if value.get("type") == "image":
            return {"type": "image", "mimeType": value.get("mimeType"), "omitted": True}
        return {k: _trim(v) for k, v in value.items() if k not in SIGNATURES}
    return value


def filter_event(ev):
    """The event to write (trimmed, stamped), or None to drop it."""
    t = ev.get("type")
    if t in DROP_TYPES:
        return None
    if t == "message_end":
        role = (ev.get("message") or {}).get("role")
        if role in DROP_ROLES:
            return None
    if t == "tool_execution_end" and isinstance(ev.get("result"), dict):
        res = ev["result"]
        ev = dict(ev, result={k: v for k, v in res.items()
                              if k not in ("details", "structuredContent")})
    ev = _trim(ev)
    ev["seen_at"] = datetime.now().astimezone().isoformat(timespec="milliseconds")
    return ev


def main():
    out = sys.stdout.buffer
    out_ok = True
    for raw in sys.stdin.buffer:  # bytes iteration splits on b"\n" only
        line = raw
        try:
            text = raw.decode("utf-8")
            stripped = text.strip()
            if stripped.startswith("{"):
                ev = json.loads(stripped)
                if isinstance(ev, dict):
                    kept = filter_event(ev)
                    if kept is None:
                        continue
                    line = (json.dumps(kept, ensure_ascii=False) + "\n").encode("utf-8")
        except Exception:
            line = raw  # not JSON or not processable: write it through unchanged
        if out_ok:
            try:
                out.write(line)
                out.flush()
            except Exception:
                out_ok = False  # keep draining stdin so pi never stalls
    return 0


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # last resort: drain the rest so the writer is never blocked
        try:
            for _ in sys.stdin.buffer:
                pass
        except Exception:
            pass
    sys.exit(0)
