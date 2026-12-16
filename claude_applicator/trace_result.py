#!/usr/bin/env python3
"""Print a worker trace's final summary or cost — both dialects (STREAM-001).

The wrappers (run_scheduled.sh, apply_one.sh, run_mail_agent.sh) call this instead of
their own inline "last result event" reads, so a pi `--mode json` trace and a Claude
stream-json trace give the same two answers. Standard library only (system python3).

Usage:
  python3 trace_result.py summary <trace>            final text, or "(no final summary in trace)"
  python3 trace_result.py cost <trace> [default]     cost in USD with 2 decimals, or <default> (0)
  python3 trace_result.py json <trace>               {"dialect", "summary", "cost_usd"}

Always exits 0 (telemetry never breaks a run); a usage error prints one line to stderr.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from obs_common import trace_result  # noqa: E402


def main(argv):
    if len(argv) < 3 or argv[1] not in ("summary", "cost", "json"):
        sys.stderr.write("usage: trace_result.py summary|cost|json <trace> [default]\n")
        return 0
    res = trace_result(argv[2])
    if argv[1] == "summary":
        print(res["summary"] or "(no final summary in trace)")
    elif argv[1] == "cost":
        default = argv[3] if len(argv) > 3 else "0"
        print("{:.2f}".format(res["cost_usd"]) if res["cost_usd"] is not None else default)
    else:
        print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
