"""Provider-specific billing notices. Local only; never gate the scheduler or store errors."""
import os
import re
import time
from pathlib import Path

from . import paths, state, usage

# Match explicit billing failures, not ordinary 429s, short-term capacity or token limits.
_EMPTY = re.compile(
    r'\b402\b|["\']?code["\']?\s*:\s*["\']?1113\b|insufficient[_ ](?:balance|credits?|quota)'
    r'|out of credits?|credit balance is too low|no resource package|billing_hard_limit_reached'
    r'|credits? (?:depleted|exhausted)|\[no_credit\]', re.I)
_PROBE = re.compile(r'^\[probe\] (?:FAILED \()?(\w+)/([^\s)]+)(?:\): | answered: )', re.M)


def exhausted(reason):
    return bool(_EMPTY.search(reason or ""))


def record(provider, empty):
    """A real Connections test is newer evidence, even when the previous round failed."""
    events = dict(state.load_state().get("credit_checks") or {})
    events[provider] = {"at": time.time_ns(), "empty": empty}
    state.update_state(credit_checks=events)


def _round(path):
    # The wrapper records the actual provider, even if the user later switches.
    # Inspect only the bounded probe header and final wrapper messages, not AI traces.
    with path.open("rb") as f:
        stat = os.fstat(f.fileno())
        head = f.read(16384).decode("utf-8", "replace")
        f.seek(max(0, stat.st_size - 16384))
        tail = f.read(16384).decode("utf-8", "replace")
    matches = list(_PROBE.finditer(head))
    if not matches:
        return None
    probe = matches[-1]
    pid = usage._provider_of(*probe.groups())
    line = head[probe.start():].splitlines()[0]
    if line.startswith("[probe] FAILED"):
        # Don't report an intermediate retry, or mistake a simple 429 for exhausted credit.
        if "[0a]" not in head or "not starting the round" not in head or not exhausted(line):
            return None
        empty = True
    else:
        empty = any(l.startswith("[3] the AI provider") and "ending the round" in l
                    and exhausted(l) for l in tail.splitlines())
    return pid, stat.st_mtime_ns, empty, path.stem


def alerts():
    """Latest confirmed result per provider. Dismissal acknowledges just one incident."""
    st = state.load_state()
    dismissed = st.get("dismissed_credits") or {}
    latest = {pid: (v["at"], v["empty"], str(v["at"]))
              for pid, v in (st.get("credit_checks") or {}).items()}
    output = Path(paths.engine_file("output"))
    try:
        logs = sorted(output.glob("scheduled_????????_??????.log"), reverse=True)
    except OSError:
        logs = []
    seen = set()
    for path in logs[:60]:
        try:
            result = _round(path)
        except OSError:
            continue
        if not result:
            continue
        pid, at, empty, token = result
        if pid not in seen and at > latest.get(pid, (0,))[0]:
            latest[pid] = (at, empty, token)
        seen.add(pid)
    return {pid: token for pid, (_, empty, token) in latest.items()
            if empty and dismissed.get(pid) != token}
