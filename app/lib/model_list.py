"""app/lib/model_list.py — which AI models the user can pick (MODELS-001, 2026-12-22).

Two sources, merged:
1. What the provider offers NOW: its own /models list, asked with the user's key (free, no
   AI call), kept only for models pi can run (`pi --list-models`), at most once a day.
2. Our picks: models.json. The copy next to this file ships with the app; a newer copy is
   read from the public release repo's `models` branch, so a recommendation can change
   without an app update.

The page shows our picks that the provider still offers first, the rest under "Not tested by
us". NOTHING here ever changes the user's model: a suggestion is a button, and saving tests
the model first. Every failure keeps the last list; with no list at all, our picks show.
Only model names leave or enter: no user data is sent, the key goes to its provider only."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone

from . import keys, paths, state

PICKS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.json")
REFRESH_S = 24 * 3600
RETRY_S = 3600          # after a failed try
NEW_DAYS = 30
MAX_OTHERS = 8
MAX_BYTES = 1024 * 1024
PROVIDERS = ("zai", "claude", "codex")   # OpenRouter: hundreds of models, a free-text field

_URLS = {
    "zai": ("https://api.z.ai/api/paas/v4/models",
            "https://open.bigmodel.cn/api/paas/v4/models"),
    "claude": ("https://api.anthropic.com/v1/models?limit=1000",),
    "codex": ("https://api.openai.com/v1/models",),
}
_KEY_IDS = {"claude": "anthropic"}
_PI_PROVIDERS = {"zai": ("zai", "zai-coding-cn"), "claude": ("anthropic",), "codex": ("openai",)}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
_DATED_RE = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2})$")
_LOCK = threading.Lock()


def cache_file():
    return os.path.join(os.path.dirname(paths.APP_STATE_FILE), "model_list.json")


# --- reading ----------------------------------------------------------------------

def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _text(value, cap):
    return re.sub(r"\s+", " ", value).strip()[:cap] if isinstance(value, str) else ""


def clean_picks(data):
    """The validated picks document, or None. It may come from the network: names must look
    like names, texts are capped, and every provider must keep at least one pick."""
    if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("picks"), dict):
        return None
    out = {"v": 1, "updated": _text(data.get("updated"), 10), "picks": {}, "replaced_by": {},
           "hide": []}
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", out["updated"]):
        return None
    for pid in PROVIDERS:
        rows, seen = [], set()
        listed = data["picks"].get(pid)
        for item in listed if isinstance(listed, list) else []:
            name = item.get("id") if isinstance(item, dict) else None
            if not isinstance(name, str) or not _ID_RE.match(name) or name in seen:
                continue
            seen.add(name)
            rows.append({"id": name, "label": _text(item.get("label"), 60) or pretty(name),
                         "note": _text(item.get("note"), 40)})
        if not rows:
            return None
        out["picks"][pid] = rows[:10]
    replaced = data.get("replaced_by")
    for old, new in (replaced.items() if isinstance(replaced, dict) else ()):
        if isinstance(new, str) and _ID_RE.match(old) and _ID_RE.match(new) and old != new:
            out["replaced_by"][old] = new
    hide = data.get("hide")
    out["hide"] = [_text(h, 30).lower() for h in (hide if isinstance(hide, list) else [])
                   if _text(h, 30)][:50]
    return out


BUNDLED = clean_picks(_read_json(PICKS_FILE))


def picks():
    """The newest valid picks: the downloaded copy when it is newer than the shipped one."""
    remote = clean_picks(_read_json(cache_file()).get("picks_doc"))
    return remote if remote and remote["updated"] > BUNDLED["updated"] else BUNDLED


def offered(pid):
    """The provider's models from the last good answer ([] = never got one)."""
    rows = (_read_json(cache_file()).get("offered") or {})
    rows = rows.get(pid) if isinstance(rows, dict) else None
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)] \
        if isinstance(rows, list) else []


def pretty(name):
    """claude-sonnet-5-6 -> Claude Sonnet 5.6 · glm-5.3-flash -> GLM 5.3 Flash."""
    text = re.sub(r"(?<=\d)-(?=\d{1,2}(?!\d))", ".", _DATED_RE.sub("", name))
    words = [w.upper() if w in ("glm", "gpt") else w[:1].upper() + w[1:] for w in text.split("-")]
    if words[0] == "GPT" and len(words) > 1:
        words[:2] = ["-".join(words[:2])]
    return " ".join(words)


def _find(rows, name):
    """The row for a name; a provider may list only the dated id of an undated name."""
    return next((r for r in rows if r["id"] == name), None) or next(
        (r for r in rows if _DATED_RE.sub("", r["id"]) == name), None)


def _age_days(created, now=None):
    return ((now or time.time()) - created) / 86400 if isinstance(created, (int, float)) and created else None


def choices(pid, saved=""):
    """[{id, label, note, group: pick|other, new}] — our picks the provider still offers,
    then its newer other models, newest first. `saved` (the user's own model) is always in
    the list, so the page can never quietly select another one."""
    if pid not in PROVIDERS:
        return []
    doc = picks()
    rows = offered(pid)
    chosen = [p for p in doc["picks"][pid] if not rows or _find(rows, p["id"])] or doc["picks"][pid]
    out = [dict(p, group="pick", new=False) for p in chosen]
    names = {p["id"] for p in doc["picks"][pid]}
    # Models older than our oldest pick are history, not a choice.
    known = [r.get("created") or 0 for r in (_find(rows, n) for n in names) if r]
    oldest = min(known) if known else 0
    others = []
    for row in rows:
        name = row["id"]
        if (name in names or not row.get("runs") or _DATED_RE.search(name) or row.get("retires")
                or (row.get("created") or 0) < oldest
                or any(h in name.lower() for h in doc["hide"])):
            continue
        age = _age_days(row.get("created"))
        if name in doc["replaced_by"]:      # we tested it; a newer pick took its place
            out.append({"id": name, "label": row.get("label") or pretty(name),
                        "note": "older", "group": "pick", "new": False})
            continue
        others.append({"id": name, "label": row.get("label") or pretty(name), "note": "",
                       "group": "other", "new": age is not None and age <= NEW_DAYS,
                       "created": row.get("created") or 0})
    others.sort(key=lambda r: r["created"], reverse=True)
    out += others[:MAX_OTHERS]
    if saved and saved not in {r["id"] for r in out}:
        row = _find(doc["picks"][pid], saved) or _find(rows, saved) or {}
        tested = saved in names or saved in doc["replaced_by"]
        out.append({"id": saved, "label": row.get("label") or pretty(saved),
                    "note": "older" if tested else "",
                    "group": "pick" if tested else "other", "new": False})
    return out


def label_for(pid, name):
    if pid not in PROVIDERS:
        return ""
    row = _find(picks()["picks"][pid], name) or _find(offered(pid), name)
    return (row or {}).get("label") or ""


def suggestion(pid, name):
    """What to tell a user whose saved model is `name`: None, or {kind, label, to, to_label,
    date}. kind: gone (the provider no longer lists it) · retiring (it named a date) ·
    newer (we recommend another one in its place)."""
    if pid not in PROVIDERS or not name:
        return None
    doc, rows = picks(), offered(pid)
    row = _find(rows, name)
    target = doc["replaced_by"].get(name) or ""
    if target and rows and not _find(rows, target):
        target = ""
    kind, date = "", ""
    if rows and row is None:
        kind = "gone"
    elif row and row.get("retires"):
        kind, date = "retiring", row["retires"]
    elif target:
        kind = "newer"
    if not kind:
        return None
    if not target:
        target = next((p["id"] for p in doc["picks"][pid]
                       if p["id"] != name and (_find(rows, p["id"]) or {}).get("retires", "") == ""
                       and _find(rows, p["id"])), "")
    return {"kind": kind, "label": label_for(pid, name) or pretty(name), "to": target,
            "to_label": label_for(pid, target) or pretty(target) if target else "", "date": date}


# --- refreshing -------------------------------------------------------------------

def _get(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("answer too large")
    return json.loads(body)


def picks_url():
    """models.json on the `models` branch of the repo this install updates from ("" = not a
    GitHub install). Read from git, so no address is typed into the code."""
    try:
        out = subprocess.run(["git", "-C", paths.ENGINE_DIR, "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    found = re.search(r"github\.com[/:]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", out.stdout.strip())
    return "https://raw.githubusercontent.com/{}/{}/models/models.json".format(*found.groups()) \
        if found else ""


def _epoch(item):
    if isinstance(item.get("created"), (int, float)):
        return int(item["created"])
    try:
        return int(datetime.strptime(str(item.get("created_at"))[:10], "%Y-%m-%d")
                   .replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0


def parse_offered(data, runs):
    """The provider's answer -> rows. `runs` = the names pi can run (None = unknown: no
    model outside our picks is offered then)."""
    rows = []
    for item in data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), list) else []:
        name = item.get("id") if isinstance(item, dict) else None
        if not isinstance(name, str) or not _ID_RE.match(name):
            continue
        retires = str(item.get("retires_at") or "")[:10]
        rows.append({"id": name, "label": _text(item.get("display_name"), 60) or pretty(name),
                     "created": _epoch(item), "runs": bool(runs) and name in runs,
                     "retires": retires if re.match(r"^\d{4}-\d{2}-\d{2}$", retires) else ""})
    return rows


def pi_catalog():
    """pi's own model details (prices, limits), refreshed by us and copied into every run's
    empty pi by worker_lib.sh — a model newer than the installed pi still runs properly."""
    return os.path.join(os.path.dirname(paths.APP_STATE_FILE), "pi_models.json")


def pi_models(pid, timeout=30):
    """The model names pi can run for a provider, seen the way a run sees them (an empty pi of
    its own, worker_lib.sh) with a fresh catalog. No AI is called; the key value is a dummy."""
    cli = state.pi_cli_path()
    if not cli:
        return None
    with tempfile.TemporaryDirectory(prefix="jobapply-pi.") as home:
        env = dict(os.environ, PI_CODING_AGENT_DIR=home)
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ZAI_API_KEY", "ZAI_CODING_CN_API_KEY"):
            env[name] = "list-only"
        store = os.path.join(home, "models-store.json")

        def call(*args):
            return subprocess.run([cli] + list(args), capture_output=True, text=True,
                                  timeout=timeout, env=env, cwd=home, stdin=subprocess.DEVNULL)
        try:
            call("update", "--models")
            if _PI_PROVIDERS[pid][0] in _read_json(store):
                tmp = pi_catalog() + ".tmp"
                shutil.copyfile(store, tmp)
                os.replace(tmp, pi_catalog())
            elif os.path.isfile(pi_catalog()):
                shutil.copyfile(pi_catalog(), store)
        except (OSError, subprocess.SubprocessError):
            pass   # an older pi, or offline: its built-in list still counts
        try:
            out = call("--list-models")
        except (OSError, subprocess.SubprocessError):
            return None
    names = {parts[1] for parts in (line.split() for line in out.stdout.splitlines())
             if len(parts) > 1 and parts[0] in _PI_PROVIDERS[pid]}
    return names or None


def _fetch_offered(pid, key):
    headers = {"Authorization": "Bearer " + key}
    if pid == "claude":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    error = None
    for url in _URLS[pid]:
        try:
            rows = parse_offered(_get(url, headers), pi_models(pid))
            if rows:
                return rows
        except Exception as exc:
            error = exc
    raise error or ValueError("empty list")


def refresh(force=False, now=None):
    """Ask what is due, one try per source; returns the sources that answered. Never raises."""
    if os.environ.get("APP_TEST") == "1" and not os.environ.get("JOBAPPLY_MODEL_LIST_TEST"):
        return []
    if not _LOCK.acquire(blocking=False):
        return []
    try:
        now = now or time.time()
        cache = _read_json(cache_file())
        tried = cache.get("tried") if isinstance(cache.get("tried"), dict) else {}
        done = cache.get("done") if isinstance(cache.get("done"), dict) else {}
        have = cache.get("offered") if isinstance(cache.get("offered"), dict) else {}
        stored = keys._load()
        secrets = {pid: (stored.get(_KEY_IDS.get(pid, pid)) or {}).get("key") for pid in PROVIDERS}

        def due(name):
            return force or (now - (done.get(name) or 0) >= REFRESH_S
                             and now - (tried.get(name) or 0) >= RETRY_S)

        ok = []
        for name in ("picks",) + tuple(p for p in PROVIDERS if secrets[p]):
            if not due(name):
                continue
            tried[name] = int(now)
            try:
                if name == "picks":
                    doc = clean_picks(_get(picks_url()))
                    if doc is None:
                        raise ValueError("not a picks file")
                    cache["picks_doc"] = doc
                else:
                    have[name] = _fetch_offered(name, secrets[name])
                done[name] = int(now)
                ok.append(name)
            except Exception:
                continue   # the last list stays
        for pid in PROVIDERS:
            if not secrets[pid]:       # no key any more: its list is not this user's
                have.pop(pid, None)
                done.pop(pid, None)
                tried.pop(pid, None)
        cache.update(v=1, tried=tried, done=done, offered=have)
        path = cache_file()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return ok
    except Exception:
        return []
    finally:
        _LOCK.release()


def refresh_soon(force=False):
    """In the background: a page never waits for a provider."""
    if os.environ.get("APP_TEST") == "1" and not os.environ.get("JOBAPPLY_MODEL_LIST_TEST"):
        return
    threading.Thread(target=refresh, kwargs={"force": force}, daemon=True).start()
