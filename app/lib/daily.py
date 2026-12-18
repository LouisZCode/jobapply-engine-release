"""Read-only Home summary of the saved daily run. Never edit or activate a schedule."""
import hmac
import json
import os
import re
import secrets
import subprocess
import sys

from . import llm, paths, profile_io

# A confirmation belongs to this server/user and the settings shown, not to
# whatever mode happened to be saved by the time an old Home page is submitted.
_SIGNING_KEY = secrets.token_bytes(32)


def _searches():
    """Let the actual planner decide which (stable, 1-based) searches run."""
    profile = profile_io.load_profile() or {}
    entries = (profile.get("job_search") or {}).get("search_queries") or []
    if not entries:
        return []
    plan = subprocess.run(
        [sys.executable, os.path.join(paths.ENGINE_DIR, "query_plan.py"),
         "--profile", paths.PROFILE_YAML, "--enabled-only"],
        capture_output=True, text=True, timeout=3, check=True,
    )
    labels = []
    for number in plan.stdout.splitlines():
        entry = entries[int(number) - 1]
        labels.append(" · ".join(str(entry[key]) for key in ("query", "location")
                                 if entry.get(key)))
    return labels


def summary(st, run_time, brain):
    provider, model, option = brain
    result = {
        "time": run_time, "mode": st["schedule_mode"], "limit": st["schedule_max_applies"],
        "model": llm.model_display(provider, model) if provider and model else "",
        "searches": [], "cap": None, "token": "", "error": "",
    }
    try:
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            config = fh.read()
    except (OSError, UnicodeError):
        result["error"] = "Save your run settings in Schedule first."
        return result

    # Schedule mirrors the settings; the wrapper reads the file. Fail closed
    # rather than advertising Prepare for a Live wrapper (or a different limit).
    def value(key):
        matches = re.findall(r"^" + key + r":([^\n]*)", config, re.M)
        return matches[0].split("#", 1)[0].strip() if len(matches) == 1 else ""

    cap = value("DAILY_APPLY_CAP")
    if (result["mode"] not in ("prepare", "live") or value("MODE") != result["mode"]
            or not re.fullmatch(r"[1-9]|10", value("MAX_APPLIES_PER_RUN"))
            or value("MAX_APPLIES_PER_RUN") != str(result["limit"])
            or not re.fullmatch(r"[1-9][0-9]*", cap)):
        result["error"] = "Run settings don’t match. Check the mode and limits in Schedule."
        return result
    result["cap"] = cap
    if (not option or not model or value("WORKER_MODEL") != model
            or not value("WORKER") or value("WORKER") != option.get("harness")):
        result["error"] = "Check your selected AI in Connections."
        return result
    try:
        result["searches"] = _searches()
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        result["error"] = "Check the job searches in your profile."
        return result
    if not result["searches"]:
        result["error"] = "Enable a job search in your profile first."
        return result
    # A new job invalidates the previous form, even if it ended immediately.
    snapshot = json.dumps([config, run_time, result["searches"],
                           (st.get("job") or {}).get("started_at")]).encode()
    result["token"] = hmac.digest(_SIGNING_KEY, snapshot, "sha256").hex()
    return result
