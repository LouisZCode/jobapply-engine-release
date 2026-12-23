"""app/lib/report_file.py — MONITOR-002: one zip a person can send when something fails.

The usage reports say THAT a run failed or a setup stopped; the reason is in the logs on that
person's Mac. build() packs the last 7 days of them. It works from a list of allowed names, so
a new kind of file stays out until someone adds it here. Never in it: the database, the CVs,
profile.yaml, the answer bank, keys, page captures, or the AI's full traces (they hold what was
typed into forms). The logs that are in it do name jobs and companies, and the AI's notes can
mention an answer: the page says so. Stored keys, key shapes and the job-site password are
replaced by "<key>" in every file."""
import datetime
import io
import json
import os
import platform
import re
import time
import zipfile

from . import friendly, keys, llm, paths, profile_io, users

DAYS = 7
MAX_FILE = 3 * 1024 * 1024      # the end of a longer file is kept
MAX_TOTAL = 40 * 1024 * 1024

_TS = r"\d{8}_\d{6}"
_OUTPUT = re.compile(
    r"^(?:(?:scheduled|run|probe_failure)_" + _TS + r"\.log|browser_report_" + _TS + r"\.md"
    r"|query_plan_" + _TS + r"\.err|launchd\w*\.log|health_check\.log|submit_blocked\.log"
    r"|health_status\.json|health_alerts\.json|rounds\.jsonl)$")
_SINGLE = re.compile(r"^[\w-]+\.json$")
_APP_LOG = re.compile(r"^app-\d{4}-\d{2}-\d{2}\.ndjson$")
_WINDOW_LOG = re.compile(r"^tower-\d{4}-\d{2}-\d{2}\.log$")
_KEY_SHAPES = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16}|AIza[0-9A-Za-z_-]{30,}|xai-[A-Za-z0-9]{20,}"
    r"|ya29\.[A-Za-z0-9_-]{40,}|ph[xc]_[A-Za-z0-9]{20,}|[0-9a-f]{32}\.[A-Za-z0-9]{16})\b")


def file_name():
    return "jobapply-report-{}-{}.zip".format(
        users.active_user() or "user", datetime.date.today().isoformat())


def _engine_home():
    return os.environ.get("JOBAPPLY_ENGINE_HOME") or os.path.join(os.path.expanduser("~"), "JobApply")


def _files():
    """[(path, name in the zip)], newest first."""
    output = paths.engine_file("output")
    places = ((output, _OUTPUT, "runs"), (os.path.join(output, "single"), _SINGLE, "runs/single"),
              (paths.APP_LOG_DIR, _APP_LOG, "app"),
              (os.path.join(_engine_home(), "logs"), _WINDOW_LOG, "window"))
    oldest, found = time.time() - DAYS * 86400, []
    for folder, allowed, inside in places:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                if allowed.match(entry.name) and entry.is_file(follow_symlinks=False):
                    changed = entry.stat().st_mtime
                    if changed >= oldest:
                        found.append((changed, entry.path, "{}/{}".format(inside, entry.name)))
            except OSError:
                continue
    return [(path, name) for _changed, path, name in sorted(found, reverse=True)]


def _secrets():
    """The values that must not appear: every stored key and the job-site password."""
    found = set()

    def walk(value):
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str) and len(value) >= 12:
            found.add(value)
    try:
        with open(keys.KEYS_FILE, encoding="utf-8") as fh:
            walk(json.load(fh))
    except (OSError, ValueError):
        pass
    try:
        password = ((profile_io.load_profile() or {}).get("account_credentials") or {}).get("password")
        if password and len(str(password)) >= 4:
            found.add(str(password))
    except Exception:
        pass
    return sorted(found, key=len, reverse=True)


def _clean(text, secrets):
    for value in secrets:
        # A JSON log holds the value escaped ("a\"b"), a plain one as it is.
        text = text.replace(value, "<key>").replace(json.dumps(value)[1:-1], "<key>")
    return _KEY_SHAPES.sub("<key>", friendly._scrub(text))


def _read(path):
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > MAX_FILE:
            fh.seek(size - MAX_FILE)
            fh.readline()   # not the half line, which could hold half a key
        return fh.read(MAX_FILE).decode("utf-8", "replace")


def _about():
    lines = ["Job Apply report file", "Made: {}".format(datetime.datetime.now().isoformat(timespec="seconds")),
             "User: {}".format(users.active_user() or "(none)")]
    try:
        with open(os.path.join(paths.REPO_ROOT, "tower-version.json"), encoding="utf-8") as fh:
            version = json.load(fh)
        lines.append("Version: {} · engine {}".format(version.get("version"), str(version.get("engine"))[:7]))
    except (OSError, ValueError, AttributeError):
        lines.append("Version: development copy")
    lines.append("macOS {} · {} · Python {}".format(
        platform.mac_ver()[0], platform.machine(), platform.python_version()))
    try:
        provider, model, _option = llm.application_brain()
        lines.append("AI: {} · {}".format(provider or "none", model or "no model"))
    except Exception:
        pass
    try:
        from . import setup_page
        done = setup_page.done_steps()
        lines.append("Setup: " + ", ".join(
            "{} {}".format(key, "done" if done[key] else "open") for key in setup_page.STEP_KEYS))
    except Exception:
        pass
    return lines


def build():
    """The zip as bytes. A file that cannot be read is named in about.txt, never fatal."""
    secrets, about, total = _secrets(), _about(), 0
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as pack:
        for path, name in _files():
            try:
                text = _clean(_read(path), secrets)
            except OSError as exc:
                about.append("Not readable: {} ({})".format(name, type(exc).__name__))
                continue
            data = text.encode("utf-8")
            if total + len(data) > MAX_TOTAL:
                about.append("Left out, the file would be too big: {}".format(name))
                continue
            total += len(data)
            pack.writestr(name, data)
        pack.writestr("about.txt", _clean("\n".join(about) + "\n", secrets))
    return out.getvalue()
