"""Read-only Home summary of the saved daily run. Never edit or activate a schedule."""
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time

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


def live_approval(run_time, limit, installed):
    """LIVE-CONFIRM (HANDOFF-001 R4): {"facts": [(label, text)], "token"} — what turning on Live
    means with exactly these settings. The token covers all of it, so a changed profile, CV,
    time or limit needs a new look."""
    profile = profile_io.load_profile() or {}
    who = profile.get("identity") or {}
    emails = list(dict.fromkeys(str(who[k]).strip() for k in ("email", "email_external") if who.get(k)))
    job_search = profile.get("job_search") or {}
    cvs = [profile.get("resume_file")] + [
        entry.get("resume") for key in ("search_queries", "cv_by_title")
        for entry in (job_search.get(key) or []) if isinstance(entry, dict)]
    cvs = list(dict.fromkeys(os.path.basename(str(cv)) for cv in cvs if cv))
    try:
        searches = _searches()
    except (OSError, subprocess.SubprocessError, IndexError, ValueError, AttributeError):
        searches = None
    try:
        with open(paths.RUN_CONFIG, encoding="utf-8") as fh:
            config = fh.read()
    except (OSError, UnicodeError):
        config = ""
    cap = re.search(r"^DAILY_APPLY_CAP:[ \t]*(\d+)", config, re.M)
    now = time.strftime("%H:%M")
    facts = [
        ("Applies as", " · ".join([str(who.get("full_name") or "").strip()] + emails).strip(" ·")
         or "Not in your profile yet"),
        ("CV", ", ".join(cvs) or "None chosen yet"),
        ("Searches", "Could not be read. Check them in your profile." if searches is None else
         "; ".join(searches[:3]) + (" and {} more".format(len(searches) - 3)
                                              if len(searches) > 3 else "")
         if searches else "None switched on"),
        ("Limit", "Up to {} per run".format(limit)
         + (", {} per day".format(cap.group(1)) if cap else "")),
        ("Next run", "{} at {}, then every day".format("Today" if run_time > now else "Tomorrow", run_time)
         if installed else "Only when you press Run now. The daily run is off."),
    ]
    covered = json.dumps([config, run_time, limit, bool(installed), cvs, emails, searches])
    return {"facts": facts,
            "token": hmac.digest(_SIGNING_KEY, b"live" + covered.encode(), "sha256").hex()}


def live_approved(token, approval):
    return (isinstance(token, str) and token.isascii()
            and hmac.compare_digest(token, approval["token"]))
